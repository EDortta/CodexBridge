from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.app.api import idempotency, permissions
from gateway.app.api.errors import ApiError
from gateway.app.core.config import settings
from gateway.app.models.entities import ExecutorModel, IssueModel
from gateway.app.services import store
from gateway.app.services.task_error_codes import task_failure_code
from gateway.app.services.agent_hub import AgentHub, hub_envelope
from gateway.app.services.audit import record_event
from gateway.app.services.issue_render import render_epic_markdown, epic_directory_slug
from gateway.app.services.issue_resolution import resolve_issue_as_mission
from gateway.app.services.forge_routing import project_forge_binding
from gateway.app.services.issue_types import IssuePlanningError
from gateway.app.mcp.tools import tool_definitions
from gateway.app.core.users import AuthenticatedPrincipal
from gateway.app.version import APP_VERSION
from shared.security import redact_sensitive_text
from shared.protocol import (
    EXECUTION_LIFECYCLE_STAGES,
    AgentEngine,
    AgentEnvelope,
    AgentMessageType,
    ApprovalDecision,
    DeliveryRequest,
    ForgeOperationKind,
    ForgeOperationRequest,
    ISSUE_REF_PATTERN,
    MaterializeRequest,
    PUSHABLE_BRANCH_PATTERN,
    STOPPABLE_TASK_STATES,
    SubmitTaskRequest,
    TaskMode,
    TaskPriority,
    TaskState,
)
from agent.codex_bridge_agent.runners.registry import get_all_engines


def _text_result(message: str, data: dict) -> dict:
    return {
        "structuredContent": data,
        "content": [{"type": "text", "text": message}],
    }


_MCP_RESULT_SCALARS = frozenset(
    {
        "final_state",
        "return_code",
        "duration_seconds",
        "started_at",
        "last_message",
        "no_changes",
        "cost_usd",
    }
)
_MCP_RESULT_STRING_LISTS = frozenset(
    {"tests_ran", "tests", "evidence", "warnings", "changed_files"}
)


def _safe_task_result_projection(raw: object) -> dict:
    """Return only documented, sanitized Engine output fields to MCP clients.

    The persisted result remains available to trusted internal audit paths, but
    command lines, raw provider events, session identifiers and Git snapshots
    are deliberately impossible to select through this allowlist.
    """
    if not isinstance(raw, dict):
        return {}
    projected: dict = {}
    for key in _MCP_RESULT_SCALARS:
        value = raw.get(key)
        if isinstance(value, str):
            projected[key] = redact_sensitive_text(value)
        elif value is None or isinstance(value, (bool, int, float)):
            if key in raw:
                projected[key] = value
    for key in _MCP_RESULT_STRING_LISTS:
        value = raw.get(key)
        if isinstance(value, list):
            projected[key] = [
                redact_sensitive_text(item)
                for item in value
                if isinstance(item, str)
            ]
    lifecycle = raw.get("execution_lifecycle")
    if isinstance(lifecycle, dict):
        safe = {}
        for key in ("workspace_verified", "changes_observed"):
            if type(lifecycle.get(key)) is bool:
                safe[key] = lifecycle[key]
        for key in ("branch", "base_branch"):
            value = lifecycle.get(key)
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9/_.-]{0,120}", value):
                safe[key] = value
        for key in ("base_commit", "result_commit"):
            commit = lifecycle.get(key)
            if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40,64}", commit):
                safe[key] = commit
        run_id = lifecycle.get("evidence_run_id")
        if isinstance(run_id, str) and re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{8}", run_id):
            safe["evidence_run_id"] = run_id
        events = lifecycle.get("events")
        if isinstance(events, list):
            safe["events"] = [e for e in events[:20] if isinstance(e, str) and e in EXECUTION_LIFECYCLE_STAGES]
        status = lifecycle.get("publication_status")
        if status in ("disabled", "unavailable", "queued", "published", "enqueue_failed", "publisher_error"):
            safe["publication_status"] = status
        projected["execution_lifecycle"] = safe
    receipt = raw.get("file_receipt")
    if isinstance(receipt, dict):
        # Expose evidence metadata, never command output or executable paths.
        allowed = {"requestId", "status", "exitCode", "instructionSha256",
                   "startedAt", "finishedAt", "timedOut", "reason"}
        projected["file_receipt"] = {
            k: redact_sensitive_text(v) if isinstance(v, str) else v
            for k, v in receipt.items()
            if k in allowed and (v is None or type(v) in (str, int, bool))
        }
    return projected


def _strip_issue_ref(raw: object) -> str:
    """Accept either the bare `IssueModel.id` or the `local:<id>` shape

    `create_issue`/`list_issues` already return as `issue_ref` -- so a caller
    that just listed issues can pass either field straight back in without
    reaching for string surgery of its own.
    """
    text = str(raw)
    if text.startswith("local:"):
        return text.split(":", 1)[1]
    return text
async def _resolve_executor_for_project(
    session: AsyncSession, hub: AgentHub, project, executor_id: str | None
) -> str:
    """The executor a forge-routed tool call should target -- the exact same

    resolution `start_development_task` already does below (an explicit
    `executor_id`, checked against the project's own allowlist, or the
    first connected -- else first known -- executor that allows this
    project), factored out because WK-20260902-forge-binding, issue #79/#80
    (PR B4) adds four more callers of it. Raises the same typed
    `HTTPException`s `start_development_task` would for the same failures,
    so a caller cannot tell which tool resolved the executor from the error
    shape alone.
    """
    if executor_id:
        executor = await session.get(ExecutorModel, executor_id)
        if executor is None:
            raise HTTPException(status_code=404, detail="unknown_executor")
        allowed_projects = json.loads(executor.metadata_json).get("allowed_projects", [])
        if project.id not in allowed_projects:
            raise HTTPException(
                status_code=409,
                detail=f"project_not_onboarded: executor {executor_id!r} does not allow project {project.id!r}.",
            )
        return executor_id
    onboarded = await store.executors_allowing_project(session, project.id)
    if not onboarded:
        raise HTTPException(
            status_code=409, detail=f"project_not_onboarded: no executor allows project {project.id!r}."
        )
    connected = [item for item in onboarded if hub.is_connected(item.id)]
    return (connected[0] if connected else onboarded[0]).id


async def _resolve_node_executor_for_project(
    session: AsyncSession, hub: AgentHub, project, node_text: str
) -> tuple[str, str]:
    """Resolve an operator-facing Bridge Node name to one eligible executor.

    The Node identifies the machine; the executor remains the protocol target.
    Keeping those two steps explicit preserves the control-plane model while
    ensuring a phrase such as "on devel3" can never spill onto another node.
    """
    try:
        node = await store.resolve_node_reference(session, node_text)
    except store.AmbiguousNodeReference as exc:
        candidates = ", ".join(f"{c.id} ({c.display_name})" for c in exc.candidates)
        raise HTTPException(status_code=409, detail=f"ambiguous_node: {candidates}")
    except ValueError:
        raise HTTPException(status_code=404, detail="unknown_node")

    if not node.enabled or node.admission_state != "enrolled":
        raise HTTPException(status_code=409, detail=f"node_unavailable:{node.id}")

    onboarded = await store.executors_allowing_project(session, project.id)
    candidates = [
        executor
        for executor in onboarded
        if executor.enabled and executor.node_id == node.id
    ]
    if not candidates:
        raise HTTPException(
            status_code=409,
            detail=f"project_not_onboarded_on_node:{project.id}:{node.id}",
        )

    connected = [executor for executor in candidates if hub.is_connected(executor.id)]
    executor = (connected or candidates)[0]
    return node.id, executor.id


async def _resolve_project_for_forge_tool(session: AsyncSession, principal, project_text: str):
    """Shared `project` resolution + access check for every forge-routed

    tool below -- one place so the five tools cannot drift on what
    "project not found" or "project access denied" means.
    """
    try:
        project = await store.resolve_project_reference(session, project_text)
    except store.AmbiguousProjectReference as exc:
        candidates = ", ".join(f"{c.id} ({c.name})" for c in exc.candidates)
        raise HTTPException(status_code=409, detail=f"ambiguous_project: {candidates}")
    except ValueError:
        raise HTTPException(status_code=404, detail="unknown_project")
    if principal is not None and not principal.can_access_project(project.id):
        raise HTTPException(status_code=403, detail="project_access_denied")
    return project


async def handle_mcp_call(
    body: dict,
    session: AsyncSession,
    hub: AgentHub,
    principal: AuthenticatedPrincipal | None = None,
) -> dict:
    method = body.get("method")
    rpc_id = body.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "protocolVersion": "2025-06-18",
                "serverInfo": {"name": "codex-bridge", "version": APP_VERSION},
                "instructions": (
                    "Nunca envie caminhos de disco. Em start_development_task, use project para o "
                    "projeto logico e node quando o operador nomear a maquina (por exemplo, "
                    "'em devel3'); use mode='analyze' para pedidos somente de leitura. Trate "
                    "tarefas sensiveis como aprovacao pendente."
                ),
                "capabilities": {"tools": {}},
            },
        }
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {"tools": tool_definitions(settings.default_engine.value)},
        }
    if method != "tools/call":
        raise HTTPException(status_code=400, detail=f"unsupported_method:{method}")

    params = body.get("params", {})
    tool_name = params.get("name")
    arguments = params.get("arguments", {})

    def require_scope(scope: str) -> None:
        if principal is None:
            raise HTTPException(status_code=401, detail="oauth_required")
        if not principal.has_scope(scope):
            raise HTTPException(status_code=403, detail=f"missing_scope:{scope}")

    def require_action(action: permissions.Action) -> None:
        # Epics/issues reuse the REST catalogue in gateway/app/api/permissions.py
        # instead of a hand-copied scope string: that catalogue is the one
        # `GET /api/v1/auth/me` and the REST routes both read, so a scope
        # rename or a re-classification (issue #8's ISSUES_WRITE_SCOPE) shows
        # up here for free instead of silently diverging on the next change.
        if principal is None:
            raise HTTPException(status_code=401, detail="oauth_required")
        if not permissions.is_allowed(principal, action):
            raise HTTPException(status_code=403, detail=f"missing_scope:{action.scope}")

    async def resolve_project_or_404(text: str) -> "store.ProjectModel":
        try:
            project = await store.resolve_project_reference(session, str(text))
        except store.AmbiguousProjectReference as exc:
            candidates = ", ".join(f"{c.id} ({c.name})" for c in exc.candidates)
            raise HTTPException(status_code=409, detail=f"ambiguous_project: {candidates}")
        except ValueError:
            raise HTTPException(status_code=404, detail="unknown_project")
        # require_action already ensured `principal` is not None for every
        # caller of this helper.
        if not principal.can_access_project(project.id):
            raise HTTPException(status_code=403, detail="project_access_denied")
        return project

    # Idempotency, extracted from A1's create_epic/create_issue (issue #78
    # review): the reserve -> detect-replay -> release-on-error -> complete
    # sequence was ~45 identical lines in each of those two branches, and
    # move_issue_to_epic below would have been a third copy. These four
    # helpers close over `session` and `principal` the same way
    # `require_action`/`resolve_project_or_404` do, so every call site keeps
    # the same shape it already had -- only the duplication is gone.
    def write_fingerprint(args: dict) -> bytes:
        """The bytes `idempotency.fingerprint` hashes, `idempotency_key` excluded.

        The key itself must not be part of what makes two requests "the same
        body" -- a caller retrying with a fresh key would otherwise fingerprint
        differently and never see a replay.
        """
        return json.dumps(
            {k: v for k, v in args.items() if k != "idempotency_key"},
            sort_keys=True, default=str,
        ).encode()

    async def reserve_idempotent(
        endpoint: str, key: str, fingerprint: str
    ) -> idempotency.ReplayedResponse | idempotency.Claim:
        # ApiError is idempotency.py's native failure (a reused key with a
        # different body, or one still in flight) -- gateway/app/api/scope.py
        # exempts `/mcp` from the app-wide ApiError handler, so left uncaught
        # this becomes a raw 500 that breaks the JSON-RPC envelope.
        try:
            return await idempotency.reserve(
                session, key=key, endpoint=endpoint, actor_id=principal.user_id,
                request_fingerprint=fingerprint,
            )
        except ApiError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc

    async def release_idempotent(endpoint: str, key: str, claim: idempotency.Claim) -> None:
        await idempotency.release(
            session, key=key, endpoint=endpoint, actor_id=principal.user_id, claim=claim
        )

    async def complete_idempotent(
        endpoint: str, key: str, claim: idempotency.Claim, status_code: int, body: dict, fingerprint: str
    ) -> None:
        try:
            await idempotency.complete(
                session, key=key, endpoint=endpoint, actor_id=principal.user_id,
                status_code=status_code, body=body, claim=claim, request_fingerprint=fingerprint,
            )
        except ApiError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc

    def require_expected_revision(current: int, expected: object) -> None:
        """`expected_revision` is mandatory on every planning-entity mutator
        this file adds after A1 (`update_issue`, `update_epic`,
        `move_issue_to_epic`): the REST side of the same domain already refuses
        a `PATCH`/link with no `If-Match` instead of treating it as "no
        opinion" (`gateway/app/api/concurrency.py:require_if_match`), and the
        MCP transport must not be laxer about the same optimistic-concurrency
        contract just because JSON-RPC has no header to forget.
        """
        if expected is None:
            raise HTTPException(status_code=400, detail="expected_revision_required")
        try:
            expected_int = int(expected)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="expected_revision_required")
        if expected_int != current:
            raise HTTPException(status_code=409, detail="stale_write")

    def require_task_access(task) -> None:
        if principal is None:
            return
        if principal.is_admin():
            return
        if task.requested_by_user_id != principal.user_id:
            raise HTTPException(status_code=403, detail="task_access_denied")

    if tool_name == "list_executors":
        require_scope("codexbridge.read")
        items = await store.list_executors(session)
        payload = {
            "executors": [
                {
                    "executor_id": item.id,
                    "display_name": item.display_name,
                    "connected": item.connected,
                    "last_seen_at": item.last_seen_at.isoformat() if item.last_seen_at else None,
                }
                for item in items
            ]
        }
        result = _text_result(f"Found {len(payload['executors'])} executors.", payload)
    elif tool_name == "executor_status":
        require_scope("codexbridge.read")
        executor = await session.get(ExecutorModel, arguments["executor_id"])
        if executor is None:
            raise HTTPException(status_code=404, detail="unknown_executor")
        payload = {
            "executor_id": executor.id,
            "connected": executor.connected,
            "worker_source_pin": isinstance(hub, AgentHub) and hub.supports_worker_pin(executor.id),
            "last_seen_at": executor.last_seen_at.isoformat() if executor.last_seen_at else None,
        }
        result = _text_result(f"Executor {executor.id} is {'online' if executor.connected else 'offline'}.", payload)
    elif tool_name == "list_projects":
        require_scope("codexbridge.read")
        items = await store.list_projects_for_executor(session, arguments["executor_id"])
        if principal is not None and not principal.is_admin():
            items = [item for item in items if principal.can_access_project(item.id)]
        payload = {
            "projects": [
                {"project_id": item.id, "name": item.name, "enabled": item.enabled}
                for item in items
            ]
        }
        result = _text_result(f"Found {len(payload['projects'])} projects.", payload)
    elif tool_name == "list_execution_evidence":
        require_scope("codexbridge.read")
        executor_id = arguments.get("executor_id")
        project_id = arguments.get("project_id")
        feature = arguments.get("feature")
        limit = arguments.get("limit", 5)
        if (not isinstance(executor_id, str) or not isinstance(project_id, str)
                or not isinstance(feature, str) or
                not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", feature) or
                type(limit) is not int or not 1 <= limit <= 20):
            raise HTTPException(status_code=422, detail="invalid_evidence_query")
        if principal is not None and not principal.can_access_project(project_id):
            raise HTTPException(status_code=403, detail="project_access_denied")
        executor = await session.get(ExecutorModel, executor_id)
        if executor is None or not executor.enabled:
            raise HTTPException(status_code=404, detail="unknown_executor")
        allowed = await store.list_projects_for_executor(session, executor_id)
        if not any(p.id == project_id and p.enabled for p in allowed):
            raise HTTPException(status_code=403, detail="project_not_allowed_for_executor")
        data = await hub.query_evidence(executor_id, project_id, feature, limit)
        result = _text_result("Read-only execution evidence query completed.", {
            "executor_id": executor_id, "project_id": project_id,
            "feature": feature, **data
        })
    elif tool_name == "submit_file_instruction":
        # Reuse the existing TaskModel queue and gateway authorization gate.
        # There is NO request for edit/implement and NO arbitrary command field.
        require_scope("codexbridge.task.submit")
        raw = arguments["instruction"]
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > 16384:
            raise HTTPException(status_code=422, detail="file_instruction_invalid")
        try:
            envelope = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="file_instruction_invalid") from exc
        if (not isinstance(envelope, dict) or set(envelope) != {
            "schemaVersion", "requestId", "project", "branch", "profile"
        } or envelope.get("schemaVersion") != 1 or
                envelope.get("project") != arguments["project_id"] or
                not all(isinstance(envelope.get(field), str) for field in (
                    "requestId", "project", "branch", "profile"
                ))):
            raise HTTPException(status_code=422, detail="file_instruction_invalid")
        request = SubmitTaskRequest(
            executor_id=arguments["executor_id"],
            project_id=arguments["project_id"],
            instruction=raw, mode=TaskMode.TEST,
            engine=AgentEngine.FILE,
            timeout_seconds=arguments["timeout_seconds"],
            priority=TaskPriority.NORMAL, run_when_available=True,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
        )
        if principal is not None and not principal.can_access_project(request.project_id):
            raise HTTPException(status_code=403, detail="project_access_denied")
        task = await store.create_task(
            session, request, hub.is_connected(request.executor_id),
            requested_by_user_id=principal.user_id if principal else None,
            requested_by_email=principal.email if principal else None,
            can_approve_push=False,
        )
        task = await store.get_task(session, task.id)
        if task.state == TaskState.QUEUED.value:
            await hub.dispatch_available(task.executor_id)
        result = _text_result("File instruction admitted to authorized TEST task queue.", {
            "task_id": task.id, "state": task.state,
            "project_id": task.project_id, "executor_id": task.executor_id,
        })
    elif tool_name == "submit_codex_task":
        require_scope("codexbridge.task.submit")
        request = SubmitTaskRequest.model_validate(arguments)
        if principal is not None and not principal.can_access_project(request.project_id):
            raise HTTPException(status_code=403, detail="project_access_denied")
        task = await store.create_task(
            session,
            request,
            hub.is_connected(request.executor_id),
            requested_by_user_id=principal.user_id if principal else None,
            requested_by_email=principal.email if principal else None,
            # WK-20260830: `submit_codex_task`'s own JSON Schema still names no
            # `delivery` field, so this is inert today -- included so the one
            # call site that DOES set `delivery` (`start_development_task`,
            # issue TBD) is not the only place this authority check exists.
            can_approve_push=bool(principal is not None and (principal.can_approve_sensitive or principal.is_admin())),
        )
        task = await store.get_task(session, task.id)
        if task.state == TaskState.QUEUED.value:
            dispatch_payload = await hub.dispatch_next(task.executor_id)
            if dispatch_payload is not None:
                await hub.send(
                    task.executor_id,
                    hub_envelope(task.executor_id, "task.dispatch", dispatch_payload),
                )
        # Additive, WK-20260903-gh67-70-read-gaps (issue #67 Objective:
        # "additively, submit_codex_task"). `executor_id` IS passed here --
        # unlike `get_task_status`/`list_recent_tasks` (poll surfaces for a
        # task that already cleared the dispatch gate), this is a submission
        # surface exactly like `start_development_task`: the queue wait is
        # meaningful right now, before dispatch, and `request.executor_id`
        # is never inferred here the way `start_development_task` infers it
        # -- the caller named it directly in the request.
        eta = await store.estimate_task_duration_seconds(
            session, project_id=task.project_id, mode=task.mode, engine=task.engine, executor_id=task.executor_id
        )
        payload = {"task_id": task.id, "mission_id": task.mission_id, "state": task.state, "expires_at": task.expires_at.isoformat(), **eta}
        result = _text_result(f"Task {task.id} created with state {task.state}.", payload)
    elif tool_name == "get_task_status":
        require_scope("codexbridge.read")
        task = await store.get_task(session, arguments["task_id"])
        if task is None:
            raise HTTPException(status_code=404, detail="unknown_task")
        require_task_access(task)
        eta = await store.estimate_task_duration_seconds(
            session, project_id=task.project_id, mode=task.mode, engine=task.engine
        )
        payload = {
            "task_id": task.id,
            "mission_id": task.mission_id,
            "state": task.state,
            "executor_id": task.executor_id,
            "project_id": task.project_id,
            "started_at": task.started_at.isoformat() if task.started_at else None,
            "completed_at": task.completed_at.isoformat() if task.completed_at else None,
            "last_error": redact_sensitive_text(task.last_error),
            "session_id": task.session_id,
            # Additive, WK-20260830-chatgpt-entry-provider-and-delivery: none
            # of the fields above changed shape or meaning -- this is what
            # keeps the four Codex-named tools answering unchanged for an
            # existing caller (57a surface inventory's coexistence rule),
            # while giving the ChatGPT scheduled-Task poll surface (the other
            # half of council finding F27) something to read.
            "engine": task.engine,
            "issue_ref": task.issue_ref,
            "delivery": json.loads(task.delivery_json) if task.delivery_json else None,
            "delivery_result": json.loads(task.delivery_result_json) if task.delivery_result_json else None,
            # Additive, WK-20260903-gh67-70-read-gaps (issue #67 Scope /
            # #70 Scope): the same estimate `start_development_task` already
            # returns at submission time, so a poller can tell whether a
            # RUNNING task is running long relative to its own history.
            # `executor_id` intentionally not passed here -- `queue_wait_seconds`
            # is about the wait BEFORE a task starts; a task this call already
            # has a status for has already cleared that gate.
            **eta,
        }
        result = _text_result(f"Task {task.id} is {task.state}.", payload)
    elif tool_name == "get_task_logs":
        require_scope("codexbridge.read")
        task = await store.get_task(session, arguments["task_id"])
        if task is None:
            raise HTTPException(status_code=404, detail="unknown_task")
        require_task_access(task)
        logs = await store.get_logs(session, arguments["task_id"], arguments.get("offset", 0))
        payload = {
            "task_id": arguments["task_id"],
            "logs": [
                {
                    "offset": item.offset,
                    "stream": item.stream,
                    "line": redact_sensitive_text(item.line),
                    "created_at": item.created_at.isoformat(),
                }
                for item in logs
            ],
        }
        result = _text_result(f"Returned {len(payload['logs'])} log lines.", payload)
    elif tool_name == "get_task_result":
        require_scope("codexbridge.read")
        task = await store.get_task(session, arguments["task_id"])
        if task is None:
            raise HTTPException(status_code=404, detail="unknown_task")
        require_task_access(task)
        try:
            stored_result = json.loads(task.result_json or "{}")
        except (TypeError, json.JSONDecodeError):
            stored_result = {}
        payload = _safe_task_result_projection(stored_result)
        # A stable category is safe to expose; arbitrary Agent error strings
        # are not. Legacy result envelopes receive the same safe fallback.
        if task.state == TaskState.FAILED.value:
            payload["error_code"] = task_failure_code(stored_result.get("error"))
        correlation = await store.worker_correlation_for_task(session, task.id)
        if correlation is not None:
            expected = {"request_id": correlation.request_id, "commit": correlation.source_commit,
                        "repository": correlation.repository}
            payload["worker_source"] = {**expected, "verified": stored_result.get("worker_source") == expected}
        payload["task_id"] = task.id
        payload["state"] = task.state
        result = _text_result(f"Loaded result for task {task.id}.", payload)
    elif tool_name == "continue_codex_session":
        require_scope("codexbridge.task.submit")
        parent = await store.get_task(session, arguments["task_id"])
        if parent is None:
            raise HTTPException(status_code=404, detail="unknown_task")
        require_task_access(parent)
        if await store.worker_correlation_for_task(session, parent.id) is not None:
            raise HTTPException(status_code=409, detail="worker_task_continuation_not_supported")
        request = SubmitTaskRequest(
            executor_id=parent.executor_id,
            project_id=parent.project_id,
            instruction=arguments["instruction"],
            mode=TaskMode(parent.mode),
            timeout_seconds=arguments["timeout_seconds"],
            priority=TaskPriority(parent.priority),
            run_when_available=True,
            expires_at=parent.expires_at,
            # WK-20260830-chatgpt-entry-provider-and-delivery / council round 1,
            # "the sweep skeptic": without this, every continuation silently
            # defaulted to AgentEngine.CODEX regardless of which engine the
            # parent task actually ran on. A parent dispatched with
            # engine="claude" captures a Claude session id in
            # parent.session_id (store_result's provider_run_ref); a
            # continuation that then defaults to "codex" would try
            # `codex exec resume <claude-session-uuid>` on the wrong CLI.
            # Before this migration every task was implicitly "codex", so
            # there was nothing to lose -- this session's own engine
            # plumbing is what made the gap reachable.
            engine=AgentEngine(parent.engine),
        )
        task = await store.create_task(
            session,
            request,
            hub.is_connected(parent.executor_id),
            continue_session_id=parent.session_id,
            requested_by_user_id=parent.requested_by_user_id,
            requested_by_email=parent.requested_by_email,
        )
        if task.state == TaskState.QUEUED.value:
            # Issue #24: unlike `submit_codex_task` (hand-rolled dispatch just
            # above), this branch had no dispatch at all — a continuation to a
            # connected, idle executor landed QUEUED and sat until an
            # unrelated event nudged the queue. `dispatch_available` is the
            # shared mechanism PR #21 introduced for the REST approve path
            # (`gateway/app/api/routes/decisions.py`'s `_resolve`); it already
            # no-ops for an offline/at-capacity executor, so this mirrors
            # `submit_codex_task`'s outcome without hand-rolling another inline
            # is_connected/dispatch_next/send sequence.
            await hub.dispatch_available(task.executor_id)
            # `dispatch_available` runs in its own session (`AgentHub`'s
            # `session_factory`) and, when it dispatches, bumps the task's
            # state (and revision) via `store.update_task_state` on that other
            # session. `task` is still the pre-dispatch row in this session's
            # identity map; `_resolve`'s same-shaped fix (`decisions.py`,
            # issue #20) refreshes for exactly this reason, so this does too —
            # otherwise the payload below would report `queued` even after a
            # successful dispatch.
            await session.refresh(task)
        payload = {"task_id": task.id, "state": task.state, "continued_from_task_id": parent.id}
        result = _text_result(f"Continuation task {task.id} created.", payload)
    elif tool_name == "cancel_codex_task":
        require_scope("codexbridge.task.cancel")
        task = await store.get_task(session, arguments["task_id"])
        if task is None:
            raise HTTPException(status_code=404, detail="unknown_task")
        require_task_access(task)
        if task.state in {TaskState.QUEUED.value, TaskState.WAITING_EXECUTOR.value, TaskState.AWAITING_APPROVAL.value}:
            task = await store.update_task_state(session, task.id, TaskState.CANCELLED)
            await record_event(
                session,
                "task",
                task.id,
                "task.stopped_by_actor",
                {
                    "actor_id": principal.user_id,
                    "actor_email": principal.email,
                    "via": "mcp",
                    "executor_notified": False,
                },
            )
            await session.commit()
        elif task.state in STOPPABLE_TASK_STATES:
            # Covers RUNNING and the four control-transitional states
            # (PAUSING/PAUSED/RESUMING/RESTARTING), all of which hold an
            # executor concurrency slot the same way RUNNING does. Issue #17's
            # own premise is that a disconnected executor still gets a durable
            # CANCELLED write, so a later reconnect replays `task.cancel` via
            # `AgentHub.register`. Sending only fired inside
            # `hub.is_connected(...)`; when the executor was offline this
            # branch matched nothing at all — no state write, no cancel sent,
            # and (state never becoming CANCELLED) nothing for the replay
            # query to ever find. The HTTP `/stop` endpoint's `STOPPABLE` set
            # (`gateway/app/api/routes/sessions.py`, shared via
            # `shared.protocol.STOPPABLE_TASK_STATES`) already wrote CANCELLED
            # unconditionally for all eight of these states; this branch used
            # to mirror only RUNNING, so a paused session survived a cancel
            # through MCP untouched — the review that closed out #17 caught
            # the gap and this branch was widened to match.
            notified = hub.is_connected(task.executor_id)
            if notified:
                await hub.send(task.executor_id, hub_envelope(task.executor_id, "task.cancel", {"task_id": task.id}))
            task = await store.update_task_state(session, task.id, TaskState.CANCELLED)
            await hub.mark_task_finished(task.executor_id, task.id)
            # HTTP `/stop` records who stopped a session
            # (`gateway/app/api/routes/sessions.py`, `task.stopped_by_actor`);
            # this branch wrote only `task.state_changed`, with no actor, so
            # "who cancelled this session" depended on which door was used —
            # unanswerable from the audit trail for the MCP one (issue #17
            # council, "the second caller").
            await record_event(
                session,
                "task",
                task.id,
                "task.stopped_by_actor",
                {
                    "actor_id": principal.user_id,
                    "actor_email": principal.email,
                    "via": "mcp",
                    "executor_notified": notified,
                },
            )
            await session.commit()
        payload = {"task_id": task.id, "state": task.state}
        result = _text_result(f"Cancellation requested for task {task.id}.", payload)
    elif tool_name == "approve_codex_task":
        require_scope("codexbridge.task.approve")
        if principal is not None and not (principal.can_approve_sensitive or principal.is_admin()):
            raise HTTPException(status_code=403, detail="approval_not_allowed")
        decision = ApprovalDecision(arguments["decision"])
        task = await store.decide_task_approval(
            session,
            arguments["task_id"],
            decision,
            arguments.get("reason"),
        )
        if task.state == TaskState.WAITING_EXECUTOR.value:
            # Issue #20: was `is_connected(...)` + `dispatch_next` + `send`
            # hand-rolled here — the REST `POST /api/v1/decisions/{id}/approve`
            # (`gateway/app/api/routes/decisions.py`) never had an equivalent
            # and left an approved task stranded in `waiting_executor` (#18,
            # duplicate). Both now call the same `AgentHub.dispatch_available`,
            # which already no-ops for an offline/at-capacity executor.
            await hub.dispatch_available(task.executor_id)
        # Issue #19: the REST path's `_resolve()` (`routes/decisions.py`)
        # already records this actor-attributed event alongside the generic
        # `task.approval_decision` `decide_task_approval` itself writes; this
        # transport never did, so an approval via MCP/ChatGPT could be seen in
        # `audit_events` but never attributed to who approved it. Mirrors
        # `cancel_codex_task`'s own `task.stopped_by_actor` fix for the same
        # gap (issue #17 council).
        await record_event(
            session,
            "task",
            task.id,
            "task.decision_resolved_by_actor",
            {
                "actor_id": principal.user_id,
                "actor_email": principal.email,
                "via": "mcp",
                "outcome": decision.value,
            },
        )
        await session.commit()
        payload = {"task_id": task.id, "state": task.state, "approval_state": task.approval_state}
        result = _text_result(f"Approval decision recorded for task {task.id}.", payload)
    elif tool_name == "start_development_task":
        # WK-20260830-chatgpt-entry-provider-and-delivery, issue #65: the
        # conversational entry point -- "resolve issue X of project Y" --
        # resolved to a real SubmitTaskRequest without the caller having to
        # invent an executor_id or an RFC-3339 expires_at.
        require_scope("codexbridge.task.submit")

        project_text = str(arguments["project"])
        try:
            project = await store.resolve_project_reference(session, project_text)
        except store.AmbiguousProjectReference as exc:
            candidates = ", ".join(f"{c.id} ({c.name})" for c in exc.candidates)
            raise HTTPException(status_code=409, detail=f"ambiguous_project: {candidates}")
        except ValueError:
            raise HTTPException(status_code=404, detail="unknown_project")

        if principal is not None and not principal.can_access_project(project.id):
            raise HTTPException(status_code=403, detail="project_access_denied")

        executor_id = arguments.get("executor_id")
        node_text = arguments.get("node")
        node_id: str | None = None
        if executor_id and node_text:
            raise HTTPException(status_code=400, detail="executor_selector_conflict")
        if node_text:
            node_id, executor_id = await _resolve_node_executor_for_project(
                session, hub, project, str(node_text)
            )
        elif executor_id:
            executor = await session.get(ExecutorModel, executor_id)
            if executor is None:
                raise HTTPException(status_code=404, detail="unknown_executor")
            allowed_projects = json.loads(executor.metadata_json).get("allowed_projects", [])
            if project.id not in allowed_projects:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"project_not_onboarded: executor {executor_id!r} does not allow project "
                        f"{project.id!r}. Register it in both /etc/codex-bridge/registry.json (on "
                        "the gateway host) and the executor's allowed-projects.json, then restart "
                        "both processes."
                    ),
                )
            node_id = executor.node_id
        else:
            onboarded = await store.executors_allowing_project(session, project.id)
            if not onboarded:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"project_not_onboarded: no executor allows project {project.id!r}. "
                        "Register it in both /etc/codex-bridge/registry.json (on the gateway host) "
                        "and the executor's allowed-projects.json, then restart both processes."
                    ),
                )
            connected = [item for item in onboarded if hub.is_connected(item.id)]
            executor = connected[0] if connected else onboarded[0]
            executor_id = executor.id
            node_id = executor.node_id

        engine_value = arguments.get("engine", settings.default_engine.value)
        # Check against the extensible engine registry instead of hardcoded list
        all_engines = get_all_engines()
        if not any(reg.engine == engine_value and reg.implemented for reg in all_engines.values()):
            # Council round 1, "the second caller": without this, the gateway
            # accepted any of the candidate engines in the tool's own
            # JSON Schema, created the task, and dispatched it -- only for
            # the executor's RunnerPool.for_engine to reject it with
            # engine_not_implemented, after already spending a dispatch
            # cycle and the executor's one concurrency slot. Refuse before
            # any of that happens.
            raise HTTPException(status_code=400, detail=f"engine_not_implemented:{engine_value}")
        mode_value = arguments.get("mode", "implement")
        allow_push = bool(arguments.get("allow_push", False))
        branch = arguments.get("branch")

        if allow_push:
            require_scope("codexbridge.task.approve")
            if principal is not None and not (principal.can_approve_sensitive or principal.is_admin()):
                raise HTTPException(status_code=403, detail="approval_not_allowed")
            if not branch:
                raise HTTPException(status_code=400, detail="branch_required_for_push")
            if not PUSHABLE_BRANCH_PATTERN.match(branch):
                raise HTTPException(status_code=400, detail="branch_not_pushable")

        issue_arg = arguments.get("issue")
        issue_ref: str | None = None
        operator_request = arguments.get("request")
        if issue_arg is not None:
            issue_ref = str(issue_arg)
            if not ISSUE_REF_PATTERN.match(issue_ref):
                raise HTTPException(status_code=400, detail="issue_ref_invalid")
            if issue_ref.startswith("gh:"):
                # GitHub issue ingestion has no owner in this codebase yet
                # (council finding F18) -- say so rather than improvising a
                # second id space.
                raise HTTPException(status_code=400, detail="issue_source_unsupported")
            if issue_ref.startswith("local:"):
                local_id = issue_ref.split(":", 1)[1]
                issue_row = await session.get(IssueModel, local_id)
                if issue_row is None or issue_row.project_id != project.id:
                    raise HTTPException(status_code=404, detail="unknown_issue")
                if not operator_request:
                    operator_request = f"Resolve issue: {issue_row.title}"
            elif not operator_request:
                # "docs:NNN"/bare NNN forms are resolved on the EXECUTOR, not
                # here -- the gateway never learns a project's real path
                # (docs/architecture.md). Only local: issues can supply a
                # title for the default objective below.
                operator_request = f"Resolve issue {issue_ref} in project {project.id}."
        if not operator_request:
            raise HTTPException(status_code=400, detail="request_or_issue_required")

        timeout_seconds = int(arguments.get("timeout_seconds", 3600))
        # Computed, never invented by the caller: submit_codex_task requires
        # an RFC-3339 expires_at the caller has to build by hand, which is
        # the single most error-prone field for an LLM caller. Generous on
        # purpose -- this bounds queueing, not execution (timeout_seconds
        # already bounds that).
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(7200, 2 * timeout_seconds))

        delivery = (
            DeliveryRequest(branch=branch, allow_push=allow_push, base_branch=arguments.get("base_branch", "development"))
            if branch
            else None
        )

        request = SubmitTaskRequest(
            executor_id=executor_id,
            project_id=project.id,
            instruction=operator_request,
            mode=TaskMode(mode_value),
            timeout_seconds=timeout_seconds,
            priority=TaskPriority(arguments.get("priority", "normal")),
            run_when_available=bool(arguments.get("run_when_available", True)),
            expires_at=expires_at,
            engine=AgentEngine(engine_value),
            issue_ref=issue_ref,
            delivery=delivery,
        )
        task = await store.create_task(
            session,
            request,
            hub.is_connected(executor_id),
            requested_by_user_id=principal.user_id if principal else None,
            requested_by_email=principal.email if principal else None,
            can_approve_push=bool(principal is not None and (principal.can_approve_sensitive or principal.is_admin())),
            # Explicit Node routing is a stronger contract than the legacy
            # executor/automatic paths: the dangerous write itself revalidates
            # Binding + Authorization instead of relying on caller discipline.
            require_active_binding=bool(node_text),
        )
        task = await store.get_task(session, task.id)
        if task.state == TaskState.QUEUED.value:
            dispatch_payload = await hub.dispatch_next(task.executor_id)
            if dispatch_payload is not None:
                await hub.send(
                    task.executor_id,
                    hub_envelope(task.executor_id, "task.dispatch", dispatch_payload),
                )

        eta = await store.estimate_task_duration_seconds(
            session, project_id=project.id, mode=mode_value, engine=engine_value, executor_id=task.executor_id
        )
        payload = {
            "task_id": task.id,
            "mission_id": task.mission_id,
            "state": task.state,
            "engine": task.engine,
            "project_id": task.project_id,
            "node_id": node_id,
            "executor_id": task.executor_id,
            "issue_ref": task.issue_ref,
            "branch": branch,
            "allow_push": allow_push,
            "expires_at": task.expires_at.isoformat(),
            **eta,
        }
        result = _text_result(
            f"Mission {task.mission_id} created with attempt {task.id} in state {task.state}, running on engine {task.engine}.",
            payload,
        )
    elif tool_name == "resolve_issue_as_mission":
        require_scope("codexbridge.task.submit")
        project = await _resolve_project_for_forge_tool(session, principal, str(arguments["project"]))

        executor_id = await _resolve_executor_for_project(session, hub, project, arguments.get("executor_id"))
        executor = await session.get(ExecutorModel, executor_id)
        if executor is None:
            raise HTTPException(status_code=404, detail="unknown_executor")

        engine_value = arguments.get("engine", settings.default_engine.value)
        all_engines = get_all_engines()
        if not any(reg.engine == engine_value and reg.implemented for reg in all_engines.values()):
            raise HTTPException(status_code=400, detail=f"engine_not_implemented:{engine_value}")

        allow_push = bool(arguments.get("allow_push", False))
        branch = arguments.get("branch")
        if allow_push:
            require_scope("codexbridge.task.approve")
            if principal is not None and not (principal.can_approve_sensitive or principal.is_admin()):
                raise HTTPException(status_code=403, detail="approval_not_allowed")
            if not branch:
                raise HTTPException(status_code=400, detail="branch_required_for_push")
            if not PUSHABLE_BRANCH_PATTERN.match(branch):
                raise HTTPException(status_code=400, detail="branch_not_pushable")
        delivery = (
            DeliveryRequest(branch=branch, allow_push=allow_push, base_branch=arguments.get("base_branch", "development"))
            if branch
            else None
        )
        try:
            resolved = await resolve_issue_as_mission(
                session,
                hub=hub,
                project_id=project.id,
                issue_ref=str(arguments["issue"]),
                executor=executor,
                objective=arguments.get("request"),
                mode=TaskMode(arguments.get("mode", "implement")),
                timeout_seconds=int(arguments.get("timeout_seconds", 3600)),
                priority=TaskPriority(arguments.get("priority", "normal")),
                run_when_available=bool(arguments.get("run_when_available", True)),
                engine=AgentEngine(engine_value),
                delivery=delivery,
                force_new=bool(arguments.get("force_new", False)),
                requested_by_user_id=principal.user_id if principal else None,
                requested_by_email=principal.email if principal else None,
                can_approve_push=bool(principal is not None and (principal.can_approve_sensitive or principal.is_admin())),
            )
        except ValueError as exc:
            if str(exc) == "unknown_issue":
                raise HTTPException(status_code=404, detail="unknown_issue") from exc
            raise
        task = resolved.task
        payload = {
            "mission_id": resolved.mission.id,
            "task_id": task.id if task else resolved.mission.active_task_id,
            "state": resolved.mission.state,
            "project_id": resolved.mission.project_id,
            "executor_id": resolved.mission.selected_executor_id,
            "issue_id": resolved.snapshot.issue.id,
            "provider": resolved.snapshot.issue.provider,
            "external_id": resolved.snapshot.issue.external_id,
            "snapshot_hash": resolved.snapshot.canonical_hash,
            "reused": resolved.reused,
            "drift_detected": resolved.drift_detected,
        }
        result = _text_result(
            f"Mission {resolved.mission.id} {'reused' if resolved.reused else 'created'} for issue {resolved.snapshot.issue.id}.",
            payload,
        )
    elif tool_name == "bind_project_forge":
        # WK-20260902-forge-binding, issue #79/#80 (PR B4). Registers the
        # DECLARED half of a project's forge binding -- see
        # `gateway/app/services/forge_routing.py`'s own module docstring for
        # why the executor still confirms the REAL remote independently,
        # live, before every operation. Gated on the admin scope: this call
        # is what turns on forge routing for every OTHER tool below, for
        # every project it names -- a capability grant, not a read or an
        # ordinary write, so it gets the same scope
        # `gateway/app/api/permissions.py` reserves for reaching beyond an
        # actor's own project (`ADMIN_SCOPE`).
        require_scope("codexbridge.admin")
        project = await _resolve_project_for_forge_tool(session, principal, str(arguments["project"]))
        repo_identity = str(arguments["repo_identity"])
        confirm = bool(arguments.get("confirm", False))
        try:
            association = await store.upsert_scm_association(
                session, project_id=project.id, repo_identity=repo_identity, confirm=confirm
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        payload = {
            "project_id": project.id,
            "repo_identity": association.repo_identity,
            "confidence": association.confidence,
        }
        result = _text_result(
            f"Project {project.id!r} bound to {association.repo_identity!r} ({association.confidence}).", payload
        )
    elif tool_name == "create_project_issue":
        # WK-20260902-forge-binding, issue #79/#80 (PR B4). The routing every
        # forge tool below shares: `project_forge_binding` is the ONE place
        # that decides "forge or local tables" (`forge_routing.py`'s own
        # docstring) -- bound routes to a GitHub write behind the same human
        # approval gate every forge write gets
        # (`shared.policy.forge_operation_policy_level`); unbound routes to
        # this gateway's own local issue tracker (issue #8), created
        # immediately, no approval required, exactly as `POST /api/v1/issues`
        # already behaves. The operator asks for the SAME tool, with the
        # SAME arguments, either way.
        require_scope("codexbridge.issues.write")
        project = await _resolve_project_for_forge_tool(session, principal, str(arguments["project"]))
        title = str(arguments["title"])
        body = arguments.get("body")
        binding = await project_forge_binding(session, project.id)
        if binding is not None:
            executor_id = await _resolve_executor_for_project(session, hub, project, arguments.get("executor_id"))
            operation = await store.create_forge_operation(
                session,
                executor_id=executor_id,
                project_id=project.id,
                operation=ForgeOperationRequest(
                    kind=ForgeOperationKind.ISSUE_OPEN, repo_identity=binding.repo_identity, title=title, body=body
                ),
                requested_by_user_id=principal.user_id if principal else None,
                requested_by_email=principal.email if principal else None,
            )
            payload = {
                "route": "forge",
                "operation_id": operation.id,
                "state": operation.state,
                "repo_identity": binding.repo_identity,
            }
            result = _text_result(
                f"Forge issue open on {binding.repo_identity!r} recorded as {operation.id}, state {operation.state}"
                " -- a human decision is required before it reaches GitHub (Decision Center).",
                payload,
            )
        else:
            try:
                issue = await store.create_issue(
                    session,
                    project_id=project.id,
                    epic_id=None,  # not exposed on this tool's schema -- use POST /api/v1/issues for epic linkage
                    title=title,
                    description=body,
                    status=None,
                    priority=None,
                    labels=None,
                    assignee_user_id=None,
                    assignee_email=None,
                    dependencies=None,
                    blocked_reason=None,
                    actor_user_id=principal.user_id if principal else "unknown",
                    actor_email=principal.email if principal else None,
                )
            except IssuePlanningError as exc:
                raise HTTPException(status_code=400, detail=exc.code)
            payload = {"route": "local", "issue_id": issue.id, "state": issue.status}
            result = _text_result(f"Local issue {issue.id} created in project {project.id!r}.", payload)
    elif tool_name == "list_project_issues":
        require_scope("codexbridge.read")
        project = await _resolve_project_for_forge_tool(session, principal, str(arguments["project"]))
        binding = await project_forge_binding(session, project.id)
        if binding is not None:
            executor_id = await _resolve_executor_for_project(session, hub, project, arguments.get("executor_id"))
            operation = await store.create_forge_operation(
                session,
                executor_id=executor_id,
                project_id=project.id,
                operation=ForgeOperationRequest(
                    kind=ForgeOperationKind.ISSUE_LIST,
                    repo_identity=binding.repo_identity,
                    state=arguments.get("state"),
                ),
            )
            # A read is born `approved` (`shared.policy.forge_operation_policy_level`)
            # -- dispatch it in the same call rather than making the caller
            # separately decide it. `dispatch_forge_operation` no-ops (returns
            # `False`) for a disconnected executor, the same posture
            # `dispatch_available` already has for a task dispatch.
            dispatched = await hub.dispatch_forge_operation(operation.id)
            payload = {
                "route": "forge",
                "operation_id": operation.id,
                "state": operation.state if not dispatched else "dispatched",
                "repo_identity": binding.repo_identity,
                "issues": [],
            }
            result = _text_result(
                f"Forge issue list on {binding.repo_identity!r} dispatched as {operation.id}; "
                "poll get_task_status-style via a future result tool once the executor replies.",
                payload,
            )
        else:
            status_filter = [arguments["state"]] if arguments.get("state") in {"open", "in_progress", "blocked", "in_review", "done", "cancelled"} else None
            rows = await store.list_issues_page(session, project_id=project.id, status=status_filter, limit=30)
            payload = {
                "route": "local",
                "issues": [
                    {"id": item.id, "title": item.title, "status": item.status, "priority": item.priority}
                    for item in rows[:30]
                ],
            }
            result = _text_result(f"Returned {len(payload['issues'])} local issues for {project.id!r}.", payload)
    elif tool_name == "comment_project_issue":
        require_scope("codexbridge.issues.write")
        project = await _resolve_project_for_forge_tool(session, principal, str(arguments["project"]))
        binding = await project_forge_binding(session, project.id)
        if binding is None:
            # No local equivalent: this gateway's own issue tracker has no
            # comment concept (issue #8's `IssueModel` has no such column or
            # table) -- an honest typed refusal, not a silent no-op or a
            # forced mapping onto something that means something else.
            raise HTTPException(status_code=409, detail="forge_binding_required")
        executor_id = await _resolve_executor_for_project(session, hub, project, arguments.get("executor_id"))
        operation = await store.create_forge_operation(
            session,
            executor_id=executor_id,
            project_id=project.id,
            operation=ForgeOperationRequest(
                kind=ForgeOperationKind.ISSUE_COMMENT,
                repo_identity=binding.repo_identity,
                issue_number=int(arguments["issue"]),
                body=str(arguments["body"]),
            ),
            requested_by_user_id=principal.user_id if principal else None,
            requested_by_email=principal.email if principal else None,
        )
        payload = {"route": "forge", "operation_id": operation.id, "state": operation.state}
        result = _text_result(
            f"Forge comment on {binding.repo_identity!r}#{arguments['issue']} recorded as {operation.id}, "
            f"state {operation.state} -- a human decision is required (Decision Center).",
            payload,
        )
    elif tool_name == "close_project_issue":
        require_scope("codexbridge.issues.write")
        project = await _resolve_project_for_forge_tool(session, principal, str(arguments["project"]))
        binding = await project_forge_binding(session, project.id)
        if binding is not None:
            executor_id = await _resolve_executor_for_project(session, hub, project, arguments.get("executor_id"))
            operation = await store.create_forge_operation(
                session,
                executor_id=executor_id,
                project_id=project.id,
                operation=ForgeOperationRequest(
                    kind=ForgeOperationKind.ISSUE_CLOSE,
                    repo_identity=binding.repo_identity,
                    issue_number=int(arguments["issue"]),
                ),
                requested_by_user_id=principal.user_id if principal else None,
                requested_by_email=principal.email if principal else None,
            )
            payload = {"route": "forge", "operation_id": operation.id, "state": operation.state}
            result = _text_result(
                f"Forge close on {binding.repo_identity!r}#{arguments['issue']} recorded as {operation.id}, "
                f"state {operation.state} -- a human decision is required (Decision Center).",
                payload,
            )
        else:
            # Same ownership check `routes/issues.py`'s own PATCH handler
            # makes before calling `store.update_issue` -- that function has
            # no project argument of its own to check against, so the
            # caller is responsible for confirming the issue named actually
            # belongs to THIS project before touching it.
            existing = await store.get_issue_for_projects(session, str(arguments["issue"]), [project.id])
            if existing is None:
                raise HTTPException(status_code=404, detail="unknown_issue")
            try:
                issue = await store.update_issue(
                    session,
                    existing.id,
                    status="done",
                    actor_user_id=principal.user_id if principal else "unknown",
                    actor_email=principal.email if principal else None,
                )
            except IssuePlanningError as exc:
                raise HTTPException(status_code=400, detail=exc.code)
            payload = {"route": "local", "issue_id": issue.id, "state": issue.status}
            result = _text_result(f"Local issue {issue.id} closed in project {project.id!r}.", payload)
    elif tool_name == "list_recent_tasks":
        require_scope("codexbridge.read")
        tasks = await store.list_recent_tasks(
            session, arguments.get("limit", 20), states=arguments.get("states")
        )
        if principal is not None and not principal.is_admin():
            tasks = [task for task in tasks if task.requested_by_user_id == principal.user_id]
        items = []
        for item in tasks:
            eta = await store.estimate_task_duration_seconds(
                session, project_id=item.project_id, mode=item.mode, engine=item.engine
            )
            items.append(
                {
                    "task_id": item.id,
                    "executor_id": item.executor_id,
                    "project_id": item.project_id,
                    "state": item.state,
                    "approval_state": item.approval_state,
                    "created_at": item.created_at.isoformat(),
                    # Additive, WK-20260830-chatgpt-entry-provider-and-delivery.
                    "engine": item.engine,
                    "branch": (json.loads(item.delivery_result_json).get("branch") if item.delivery_result_json else None),
                    "pushed": (json.loads(item.delivery_result_json).get("pushed") if item.delivery_result_json else None),
                    # Additive, WK-20260903-gh67-70-read-gaps (issue #70
                    # Scope): `issue_ref` and the full delivery outcome
                    # object -- `branch`/`pushed` above stay exactly as they
                    # were (an existing caller reading them keeps working
                    # unchanged) rather than being replaced by this richer
                    # shape. `delivery` is `None`, never a fabricated object
                    # with null fields, for a task that never had a delivery
                    # outcome recorded.
                    "issue_ref": item.issue_ref,
                    "delivery": json.loads(item.delivery_result_json) if item.delivery_result_json else None,
                    **eta,
                }
            )
        payload = {"tasks": items}
        result = _text_result(f"Returned {len(payload['tasks'])} tasks.", payload)
    elif tool_name == "create_epic":
        # Issue #78: exposes the same store.create_epic REST already tests
        # (gateway/app/api/routes/epics.py) over the MCP/ChatGPT transport, for
        # a project that may have no forge at all -- planning entities live in
        # this gateway's own tables, not in GitHub.
        require_action(permissions.EPICS_CREATE)
        project = await resolve_project_or_404(arguments["project"])

        idempotency_key = arguments.get("idempotency_key")
        endpoint = "mcp:create_epic"
        request_fingerprint = idempotency.fingerprint(write_fingerprint(arguments))
        claim = None
        if idempotency_key:
            outcome = await reserve_idempotent(endpoint, idempotency_key, request_fingerprint)
            if isinstance(outcome, idempotency.ReplayedResponse):
                result = _text_result(f"Epic {outcome.body['epic_id']} already existed.", outcome.body)
                return {"jsonrpc": "2.0", "id": rpc_id, "result": result}
            claim = outcome

        try:
            epic = await store.create_epic(
                session,
                project_id=project.id,
                title=str(arguments["title"]),
                description=arguments.get("description"),
                status=arguments.get("status"),
                actor_user_id=principal.user_id,
                actor_email=principal.email,
            )
        except IssuePlanningError as exc:
            if claim is not None:
                await release_idempotent(endpoint, idempotency_key, claim)
            raise HTTPException(status_code=400, detail=f"validation_failed:{exc.field}:{exc.code}") from exc
        except Exception:
            if claim is not None:
                await release_idempotent(endpoint, idempotency_key, claim)
            raise

        payload = {
            "epic_id": epic.id,
            "project_id": epic.project_id,
            "title": epic.title,
            "description": epic.description,
            "status": epic.status,
            # Additive since A1: `update_epic` needs the caller to know the
            # current revision to fill `expected_revision` with, the same way
            # `ETag` lets a REST caller fill `If-Match`.
            "revision": epic.revision,
            # Additive, WK-20260902-issue-materialize (issue #78, Commit 1):
            # null until `publish_epic_to_repo` succeeds -- lets the operator
            # tell "drafted, not in git yet" apart from "published".
            "materialized_path": epic.materialized_path,
            "materialized_revision": epic.materialized_revision,
        }
        if claim is not None:
            await complete_idempotent(endpoint, idempotency_key, claim, 201, payload, request_fingerprint)
        result = _text_result(f"Epic {epic.id} created.", payload)
    elif tool_name == "list_epics":
        require_action(permissions.EPICS_READ)
        project = await resolve_project_or_404(arguments["project"])
        limit = int(arguments.get("limit", 20))
        rows = await store.list_epics_page(
            session, project_id=project.id, status=arguments.get("status"), limit=limit + 1
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        payload = {
            "epics": [
                {
                    "epic_id": epic.id,
                    "project_id": epic.project_id,
                    "title": epic.title,
                    "description": epic.description,
                    "status": epic.status,
                    "revision": epic.revision,
                    "materialized_path": epic.materialized_path,
                    "materialized_revision": epic.materialized_revision,
                }
                for epic in rows
            ],
            "has_more": has_more,
        }
        result = _text_result(f"Found {len(payload['epics'])} epics.", payload)
    elif tool_name == "update_epic":
        # Issue #78 / WK-20260902-epic-update-and-move: mirrors
        # `PATCH /api/v1/epics/{epicId}` (gateway/app/api/routes/epics.py)
        # over MCP. `expected_revision` plays the role `If-Match` plays there
        # -- required, not optional, so this transport is not laxer than REST
        # about the same optimistic-concurrency contract.
        require_action(permissions.EPICS_UPDATE)
        epic_id = str(arguments["epic_id"])
        epic = await store.get_epic(session, epic_id)
        # A hidden epic (unknown, or in a project this principal cannot see)
        # answers the same `unknown_epic` a nonexistent one would -- the same
        # probing-prevention rule `get_epic_for_projects` applies on the REST
        # side, which is why this is 404 and not 403.
        if epic is None or not principal.can_access_project(epic.project_id):
            raise HTTPException(status_code=404, detail="unknown_epic")
        require_expected_revision(epic.revision, arguments.get("expected_revision"))

        # Only keys the caller actually sent reach the store -- the MCP
        # equivalent of `UpdateEpicRequest.model_dump(exclude_unset=True)`:
        # JSON-RPC already distinguishes an omitted key from one sent `null`,
        # so no pydantic model is needed to preserve that distinction.
        kwargs = {
            field: arguments[field]
            for field in ("title", "description", "status")
            if field in arguments
        }
        try:
            updated = await store.update_epic(
                session, epic_id, actor_user_id=principal.user_id, actor_email=principal.email, **kwargs,
            )
        except IssuePlanningError as exc:
            raise HTTPException(status_code=400, detail=f"validation_failed:{exc.field}:{exc.code}") from exc

        payload = {
            "epic_id": updated.id,
            "project_id": updated.project_id,
            "title": updated.title,
            "description": updated.description,
            "status": updated.status,
            "revision": updated.revision,
            "materialized_path": updated.materialized_path,
            "materialized_revision": updated.materialized_revision,
        }
        result = _text_result(f"Epic {updated.id} updated.", payload)
    elif tool_name == "create_issue":
        require_action(permissions.ISSUES_CREATE)
        project = await resolve_project_or_404(arguments["project"])

        epic_id = arguments.get("epic_id")
        if epic_id is not None:
            # Pre-checked here, distinct from the IssuePlanningError store.create_issue
            # would otherwise raise for the same condition: this is a reference the
            # caller should have gotten right by listing epics first (like an
            # unknown project or issue), not a malformed field on this request's own
            # body -- so it gets its own typed detail instead of validation_failed's
            # generic shape.
            epic_row = await store.get_epic_for_projects(session, str(epic_id), [project.id])
            if epic_row is None:
                raise HTTPException(status_code=404, detail="unknown_epic")

        idempotency_key = arguments.get("idempotency_key")
        endpoint = "mcp:create_issue"
        request_fingerprint = idempotency.fingerprint(write_fingerprint(arguments))
        claim = None
        if idempotency_key:
            outcome = await reserve_idempotent(endpoint, idempotency_key, request_fingerprint)
            if isinstance(outcome, idempotency.ReplayedResponse):
                result = _text_result(f"Issue {outcome.body['issue_id']} already existed.", outcome.body)
                return {"jsonrpc": "2.0", "id": rpc_id, "result": result}
            claim = outcome

        try:
            issue = await store.create_issue(
                session,
                project_id=project.id,
                epic_id=str(epic_id) if epic_id is not None else None,
                title=str(arguments["title"]),
                description=arguments.get("description"),
                status=arguments.get("status"),
                priority=arguments.get("priority"),
                labels=arguments.get("labels"),
                assignee_user_id=arguments.get("assignee_user_id"),
                assignee_email=arguments.get("assignee_email"),
                dependencies=arguments.get("dependencies"),
                blocked_reason=arguments.get("blocked_reason"),
                actor_user_id=principal.user_id,
                actor_email=principal.email,
            )
        except IssuePlanningError as exc:
            if claim is not None:
                await release_idempotent(endpoint, idempotency_key, claim)
            raise HTTPException(status_code=400, detail=f"validation_failed:{exc.field}:{exc.code}") from exc
        except Exception:
            if claim is not None:
                await release_idempotent(endpoint, idempotency_key, claim)
            raise

        payload = {
            "issue_id": issue.id,
            # Same shape ISSUE_REF_PATTERN (shared/protocol.py) already accepts
            # and start_development_task already resolves -- an issue created
            # in chat goes straight to execution without a second id space.
            "issue_ref": f"local:{issue.id}",
            "project_id": issue.project_id,
            "epic_id": issue.epic_id,
            "title": issue.title,
            "description": issue.description,
            "status": issue.status,
            "priority": issue.priority,
            "labels": json.loads(issue.labels_json or "[]"),
            "assignee_user_id": issue.assignee_user_id,
            "assignee_email": issue.assignee_email,
            "dependencies": json.loads(issue.dependencies_json or "[]"),
            "blocked_reason": issue.blocked_reason,
            # Additive since A1, same reason as create_epic's: `update_issue`
            # and `move_issue_to_epic` need it for `expected_revision`.
            "revision": issue.revision,
            # Additive, WK-20260902-issue-materialize (issue #78, Commit 1).
            "materialized_path": issue.materialized_path,
            "materialized_revision": issue.materialized_revision,
        }
        if claim is not None:
            await complete_idempotent(endpoint, idempotency_key, claim, 201, payload, request_fingerprint)
        result = _text_result(f"Issue {issue.id} created.", payload)
    elif tool_name == "list_issues":
        require_action(permissions.ISSUES_READ)
        project = await resolve_project_or_404(arguments["project"])
        limit = int(arguments.get("limit", 20))
        rows = await store.list_issues_page(
            session,
            project_id=project.id,
            status=arguments.get("status"),
            priority=arguments.get("priority"),
            epic_id=arguments.get("epic_id"),
            assignee_user_id=arguments.get("assignee_user_id"),
            limit=limit + 1,
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        payload = {
            "issues": [
                {
                    "issue_id": issue.id,
                    "issue_ref": f"local:{issue.id}",
                    "project_id": issue.project_id,
                    "epic_id": issue.epic_id,
                    "title": issue.title,
                    "description": issue.description,
                    "status": issue.status,
                    "priority": issue.priority,
                    "labels": json.loads(issue.labels_json or "[]"),
                    "assignee_user_id": issue.assignee_user_id,
                    "assignee_email": issue.assignee_email,
                    "dependencies": json.loads(issue.dependencies_json or "[]"),
                    "blocked_reason": issue.blocked_reason,
                    "revision": issue.revision,
                    "materialized_path": issue.materialized_path,
                    "materialized_revision": issue.materialized_revision,
                }
                for issue in rows
            ],
            "has_more": has_more,
        }
        result = _text_result(f"Found {len(payload['issues'])} issues.", payload)
    elif tool_name == "update_issue":
        # Mirrors `PATCH /api/v1/issues/{issueId}` (gateway/app/api/routes/issues.py)
        # over MCP. `epicId` is absent here for the same reason it is absent
        # from the REST body: `move_issue_to_epic` (this file) /
        # `POST /api/v1/epics/{epicId}/issues/{issueId}` (REST) is the one
        # mechanism that moves an issue between epics.
        require_action(permissions.ISSUES_UPDATE)
        issue_id = _strip_issue_ref(arguments["issue_id"])
        issue = await store.get_issue(session, issue_id)
        if issue is None or not principal.can_access_project(issue.project_id):
            raise HTTPException(status_code=404, detail="unknown_issue")
        require_expected_revision(issue.revision, arguments.get("expected_revision"))

        kwargs = {
            field: arguments[field]
            for field in (
                "title", "description", "status", "priority", "labels",
                "assignee_user_id", "assignee_email", "dependencies", "blocked_reason",
            )
            if field in arguments
        }
        try:
            updated = await store.update_issue(
                session, issue_id, actor_user_id=principal.user_id, actor_email=principal.email, **kwargs,
            )
        except IssuePlanningError as exc:
            raise HTTPException(status_code=400, detail=f"validation_failed:{exc.field}:{exc.code}") from exc

        payload = {
            "issue_id": updated.id,
            "issue_ref": f"local:{updated.id}",
            "project_id": updated.project_id,
            "epic_id": updated.epic_id,
            "title": updated.title,
            "description": updated.description,
            "status": updated.status,
            "priority": updated.priority,
            "labels": json.loads(updated.labels_json or "[]"),
            "assignee_user_id": updated.assignee_user_id,
            "assignee_email": updated.assignee_email,
            "dependencies": json.loads(updated.dependencies_json or "[]"),
            "blocked_reason": updated.blocked_reason,
            "revision": updated.revision,
            "materialized_path": updated.materialized_path,
            "materialized_revision": updated.materialized_revision,
        }
        result = _text_result(f"Issue {updated.id} updated.", payload)
    elif tool_name == "move_issue_to_epic":
        # Mirrors `POST /api/v1/epics/{epicId}/issues/{issueId}`
        # (gateway/app/api/routes/epics.py:link_issue) over MCP -- the only
        # mechanism, on either transport, that changes which epic an issue
        # belongs to. Idempotency mirrors that REST pair's own
        # `Idempotency-Key`; `expected_revision` mirrors its required
        # `If-Match` on the issue's revision.
        require_action(permissions.EPICS_LINK_ISSUE)
        issue_id = _strip_issue_ref(arguments["issue_id"])
        epic_id = str(arguments["epic_id"])
        issue = await store.get_issue(session, issue_id)
        if issue is None or not principal.can_access_project(issue.project_id):
            raise HTTPException(status_code=404, detail="unknown_issue")
        epic = await store.get_epic_for_projects(session, epic_id, [issue.project_id])
        if epic is None:
            raise HTTPException(status_code=404, detail="unknown_epic")

        # Idempotency replay is checked BEFORE `expected_revision`, mirroring
        # `link_issue`'s own order (reserve/replay, then `require_if_match`):
        # a retried call arrives after the first one already bumped the
        # revision, so validating `expected_revision` against the NEW current
        # value first would turn a legitimate replay into a false
        # `stale_write` -- the exact bug this ordering avoids.
        idempotency_key = arguments.get("idempotency_key")
        endpoint = "mcp:move_issue_to_epic"
        request_fingerprint = idempotency.fingerprint(write_fingerprint(arguments))
        claim = None
        if idempotency_key:
            outcome = await reserve_idempotent(endpoint, idempotency_key, request_fingerprint)
            if isinstance(outcome, idempotency.ReplayedResponse):
                result = _text_result(f"Issue {outcome.body['issue_id']} moved to epic {outcome.body['epic_id']}.", outcome.body)
                return {"jsonrpc": "2.0", "id": rpc_id, "result": result}
            claim = outcome

        try:
            require_expected_revision(issue.revision, arguments.get("expected_revision"))
            updated = await store.link_issue_to_epic(
                session, issue_id=issue_id, epic_id=epic_id,
                actor_user_id=principal.user_id, actor_email=principal.email,
            )
        except IssuePlanningError as exc:
            if claim is not None:
                await release_idempotent(endpoint, idempotency_key, claim)
            raise HTTPException(status_code=400, detail=f"validation_failed:{exc.field}:{exc.code}") from exc
        except Exception:
            if claim is not None:
                await release_idempotent(endpoint, idempotency_key, claim)
            raise

        payload = {
            "issue_id": updated.id,
            "issue_ref": f"local:{updated.id}",
            "project_id": updated.project_id,
            "epic_id": updated.epic_id,
            "revision": updated.revision,
            "materialized_path": updated.materialized_path,
            "materialized_revision": updated.materialized_revision,
        }
        if claim is not None:
            await complete_idempotent(endpoint, idempotency_key, claim, 200, payload, request_fingerprint)
        result = _text_result(f"Issue {updated.id} moved to epic {updated.epic_id}.", payload)
    elif tool_name == "publish_epic_to_repo":
        # Issue #78, WK-20260902-issue-materialize / Commit 2d. Bridges an
        # `EpicModel`/`IssueModel` planned in ChatGPT (A1/A2's tools) into a
        # versioned file in the PROJECT's own repository. `render_epic_
        # markdown` is a pure function (`gateway/app/services/issue_render.py`)
        # -- everything that decides bytes-on-disk happens here, synchronously,
        # against exactly the row a human already approved in this
        # conversation. What crosses the wire to the executor is that already-
        # rendered content, never a second instruction telling an LLM to
        # "write this file" -- see that module's docstring for why a
        # `submit_codex_task` detour would be the wrong tool.
        require_action(permissions.EPICS_PUBLISH)
        epic_id = str(arguments["epic_id"])
        epic = await store.get_epic(session, epic_id)
        if epic is None or not principal.can_access_project(epic.project_id):
            raise HTTPException(status_code=404, detail="unknown_epic")

        issue_rows = await store.list_issues_page(
            session, project_id=epic.project_id, epic_id=epic.id, limit=1000
        )

        executor_id = arguments.get("executor_id")
        if executor_id:
            executor = await session.get(ExecutorModel, executor_id)
            if executor is None:
                raise HTTPException(status_code=404, detail="unknown_executor")
            allowed_projects = json.loads(executor.metadata_json).get("allowed_projects", [])
            if epic.project_id not in allowed_projects:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"project_not_onboarded: executor {executor_id!r} does not allow project "
                        f"{epic.project_id!r}. Register it in both /etc/codex-bridge/registry.json "
                        "(on the gateway host) and the executor's allowed-projects.json, then "
                        "restart both processes."
                    ),
                )
            if not hub.is_connected(executor_id):
                # Never a silently queued write: the operator asked for a file
                # to land in git NOW, and a fire-and-forget dispatch to an
                # offline executor would report success while nothing
                # happened. See `AgentMessageType.ISSUE_MATERIALIZE`'s own
                # docstring (shared/protocol.py).
                raise HTTPException(
                    status_code=409, detail=f"executor_not_connected: executor {executor_id!r} is not connected right now."
                )
        else:
            onboarded = await store.executors_allowing_project(session, epic.project_id)
            if not onboarded:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"project_not_onboarded: no executor allows project {epic.project_id!r}. "
                        "Register it in both /etc/codex-bridge/registry.json (on the gateway host) "
                        "and the executor's allowed-projects.json, then restart both processes."
                    ),
                )
            connected = [item for item in onboarded if hub.is_connected(item.id)]
            if not connected:
                raise HTTPException(
                    status_code=409,
                    detail=f"executor_not_connected: no connected executor allows project {epic.project_id!r}.",
                )
            executor_id = connected[0].id

        branch = arguments.get("branch")
        allow_push = bool(arguments.get("allow_push", False))
        if allow_push and not branch:
            raise HTTPException(status_code=400, detail="branch_required_for_push")
        delivery = None
        if branch:
            if allow_push:
                require_scope("codexbridge.task.approve")
                if principal is not None and not (principal.can_approve_sensitive or principal.is_admin()):
                    raise HTTPException(status_code=403, detail="approval_not_allowed")
                if not PUSHABLE_BRANCH_PATTERN.match(branch):
                    raise HTTPException(status_code=400, detail="branch_not_pushable")
            delivery = DeliveryRequest(
                branch=branch,
                allow_push=allow_push,
                base_branch=arguments.get("base_branch", "development"),
                commit_subject=arguments.get("commit_subject"),
            )

        files = render_epic_markdown(epic, issue_rows)
        materialize_request = MaterializeRequest(
            epic_id=epic.id,
            project_id=epic.project_id,
            slug=epic_directory_slug(epic),
            files=files,
            existing_path=epic.materialized_path,
            epic_revision=epic.revision,
            issue_revisions={issue.id: issue.revision for issue in issue_rows},
            delivery=delivery,
        )
        await hub.send(
            executor_id,
            hub_envelope(executor_id, AgentMessageType.ISSUE_MATERIALIZE.value, materialize_request.model_dump(mode="json")),
        )

        payload = {
            "epic_id": epic.id,
            "executor_id": executor_id,
            "status": "dispatched",
            "existing_path": epic.materialized_path,
            "file_count": len(files),
        }
        result = _text_result(
            f"Materialization of epic {epic.id} ({len(files)} files) dispatched to executor {executor_id}.",
            payload,
        )
    elif tool_name == "create_reminder":
        # WK-20260830-chatgpt-entry-provider-and-delivery, issue #71. Runs on
        # the gateway, not the executor -- see google_calendar.py's module
        # docstring for why (a reminder's whole value is a synchronous reply
        # in the same conversation, and devel3 being asleep must not mean a
        # silently queued reminder).
        require_scope("codexbridge.reminders.write")
        import httpx as _httpx

        from gateway.app.core.config import settings as _settings
        from gateway.app.services import google_calendar as _calendar

        calendar_config = _calendar.CalendarConfig(
            credentials_file=_settings.google_calendar_credentials_file or "",
            calendar_id=_settings.google_calendar_id or "",
        )
        actor = principal.email or principal.user_id if principal is not None else "unknown"
        try:
            async with _httpx.AsyncClient() as _client:
                reminder = await _calendar.create_reminder(
                    config=calendar_config,
                    client=_client,
                    user_id=actor,
                    text=arguments["text"],
                    when=arguments["when"],
                    notes=arguments.get("notes"),
                    lead_minutes=int(arguments.get("lead_minutes", 0)),
                    idempotency_key=arguments.get("idempotency_key"),
                )
        except (_calendar.CalendarConfigError, _calendar.CalendarAccessError) as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        verb = "criado" if reminder["created"] else "ja existia"
        result = _text_result(
            f"Lembrete {verb} para {reminder['scheduled_for']} ({reminder['timezone']}).",
            reminder,
        )
    elif tool_name == "cancel_reminder":
        require_scope("codexbridge.reminders.write")
        import httpx as _httpx

        from gateway.app.core.config import settings as _settings
        from gateway.app.services import google_calendar as _calendar

        calendar_config = _calendar.CalendarConfig(
            credentials_file=_settings.google_calendar_credentials_file or "",
            calendar_id=_settings.google_calendar_id or "",
        )
        try:
            async with _httpx.AsyncClient() as _client:
                cancelled = await _calendar.cancel_reminder(
                    config=calendar_config, client=_client, reminder_id=arguments["reminder_id"]
                )
        except (_calendar.CalendarConfigError, _calendar.CalendarAccessError) as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        result = _text_result(f"Lembrete {cancelled['reminder_id']} cancelado.", cancelled)
    else:
        raise HTTPException(status_code=404, detail=f"unknown_tool:{tool_name}")
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}
