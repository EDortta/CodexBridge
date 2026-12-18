from __future__ import annotations

import json
import re
import statistics
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import and_, case, delete, func, null, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.app.models.entities import (
    AndroidBuildModel,
    ArtifactDownloadTokenModel,
    ArtifactModel,
    AuditEventModel,
    ConversationMessageModel,
    ConversationModel,
    ConversationReadStateModel,
    DiscoveredResourceModel,
    EpicModel,
    ExecutorModel,
    ForgeOperationModel,
    IssueModel,
    MessageReceiptModel,
    MissionAttemptModel,
    MissionEventModel,
    MissionIssueSnapshotModel,
    MissionModel,
    NotificationPreferenceModel,
    NodeInviteModel,
    NodeModel,
    OAuthAccessTokenModel,
    ControlSessionModel,
    OAuthAuthorizationCodeModel,
    OAuthRefreshTokenModel,
    ProjectAuthorizationModel,
    ProjectModel,
    ScmAssociationModel,
    TaskLogModel,
    TaskModel,
    WorkspaceBindingModel,
    WorkerMissionCorrelationModel,
)
from gateway.app.services.artifact_storage import validate_storage_path
from gateway.app.services.artifact_types import (
    ANDROID_ENVIRONMENTS,
    ARTIFACT_ORIGINS,
    ARTIFACT_TYPES,
    CONTENT_TYPE_RE,
    DEFAULT_CONTENT_TYPE,
    MAX_CHANGELOG_LENGTH,
    NAME_RE,
    PACKAGE_NAME_RE,
    SHA256_RE,
    VERSION_RE,
    ArtifactError,
    normalize_fingerprint,
)
from gateway.app.services.audit import record_event
from gateway.app.services.task_error_codes import task_failure_code
from gateway.app.services.conversation_types import (
    MAX_ATTACHMENT_ID_LENGTH,
    MAX_ATTACHMENTS_PER_MESSAGE,
    MAX_MESSAGE_BODY_LENGTH,
    ConversationPlanningError,
)
from gateway.app.services.discovery_types import (
    DECIDABLE_DISCOVERY_STATES,
    DiscoveryAdoptionError,
)
from gateway.app.services.issue_types import (
    DEFAULT_EPIC_STATUS,
    DEFAULT_ISSUE_PRIORITY,
    DEFAULT_ISSUE_STATUS,
    EPIC_STATUSES,
    ISSUE_PRIORITIES,
    ISSUE_STATUSES,
    IssuePlanningError,
)
from gateway.app.services.mission_completion import (
    build_completion_evidence,
    completion_policy_from_project_config,
    evaluate_completion_gate,
)
from gateway.app.services.mission_types import (
    MissionState,
    MissionTransitionError,
    TERMINAL_MISSION_STATES,
    assert_legal_transition,
    mission_state_from_task_state,
)
from shared.policy import evaluate_task_policy, forge_operation_policy_level
from shared.protocol import (
    EXECUTION_LIFECYCLE_STAGES,
    AgentEngine,
    ApprovalDecision,
    BindingState,
    Capability,
    DEFAULT_CANCEL_REPLAY_MAX_AGE_SECONDS,
    DEFAULT_CONTROL_REPLAY_MAX_AGE_SECONDS,
    DiscoveredState,
    DiscoveryReport,
    DiscoveryRoot,
    DeliveryRequest,
    ExecutorRegistration,
    NodeAnnouncement,
    ForgeOperationKind,
    ForgeOperationRequest,
    PolicyLevel,
    ProjectRegistration,
    REPO_IDENTITY_PATTERN,
    STOPPABLE_TASK_STATES,
    SubmitTaskRequest,
    TaskMode,
    TaskPriority,
    TaskState,
    capabilities_to_modes,
)
from shared.security import hash_resource_key, hash_token


# `entity_type` of every row the credential lifecycle writes. A literal at each
# call site would have made the retention window's scope a coincidence of
# spelling.
AUTH_ENTITY_TYPE = "auth"

# The auth event types `purge_expired_audit_events` may age out: the high-volume
# ones, driven by an unauthenticated caller (`auth.sign_in_failed`) or by a
# client rotating on a schedule (`auth.token_refreshed`, `auth.signed_in`).
# `auth.credentials_revoked` is deliberately absent — it carries the theft record
# (`reason: "refresh_token_reuse"`) and the forced-revocation record
# (`account_unavailable`), breach evidence a spam-retention window must not
# delete — and so is any future incident type. Named here rather than inline so
# adding an event type is a deliberate decision about whether it is spam.
AUTH_SWEEPABLE_EVENT_TYPES = frozenset(
    {"auth.sign_in_failed", "auth.token_refreshed", "auth.signed_in"}
)

# `entity_type` of a notification-preference change (issue #13). Its `entity_id`
# is a user id, not a project entity, so it is outside
# `event_types.DELIVERABLE_ENTITY_TYPES` and can never reach the mobile event
# stream — the same construction that keeps `auth` rows off it.
NOTIFICATION_ENTITY_TYPE = "notification"

MISSION_ENTITY_TYPE = "mission"


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def upsert_registry(
    session: AsyncSession,
    executors: list[ExecutorRegistration],
    projects: list[ProjectRegistration],
) -> None:
    """Seed executors and projects from `registry.json` — issue #76's contract
    change to what this file means.

    **Before #76, `registry.json` was continuously authoritative.** Every
    startup rewrote `enabled`, `display_name` and `metadata_json` on a row
    that already existed, from whatever the file currently said. That made
    `POST /api/v1/nodes/{id}/revoke` (issue #76) impossible to keep: an
    operator revokes a node through the API, the gateway restarts for any
    unrelated reason, and the next boot finds the row still listed in
    `registry.json` — unrevoked, un-consulted — and dutifully puts it back
    exactly as the file says. The API's decision would not survive a restart
    it never touched, which is precisely the "revoking is theatre" defect
    issue #76 names in writing.

    **After #76, the file is a seed, not a source of truth: it creates what
    is absent and never touches a row that already exists.** `enabled`,
    `display_name` and `metadata_json` on an existing row are the operator's
    (or the API's) to own from the moment the row exists; the file gets to
    choose them once, at creation, and never again. The identical rule
    applies to `projects` below, for the identical reason — nothing revokes a
    project today, but the moment something does, the silent-revert bug would
    exist for it too if this loop still overwrote existing rows.

    **One deliberate exception: `machine_token_hash`.** Filling in an EMPTY
    hash from the row's own `metadata_json["machine_token"]` is not
    overwriting a decision — there is no hash there yet to overwrite — and
    `/agent/ws` (`gateway/app/main.py:agent_ws`) now authenticates against
    that hash column exclusively, never against `metadata_json` directly.
    Without this backfill, every executor `registry.json` seeded before this
    column existed — which is every executor in every deployment upgrading
    onto this build — would lose its connection the moment this build starts,
    because the column `agent_ws` reads would be empty for all of them.
    `metadata_json` itself is still never rewritten on an existing row: only
    the hash column, and only while it is still empty.
    """
    for executor in executors:
        current = await session.get(ExecutorModel, executor.executor_id)
        if current is None:
            metadata_json = json.dumps(executor.model_dump(mode="json"), ensure_ascii=True)
            current = ExecutorModel(
                id=executor.executor_id,
                display_name=executor.display_name,
                enabled=executor.enabled,
                connected=False,
                metadata_json=metadata_json,
                machine_token_hash=hash_token(executor.machine_token),
            )
            session.add(current)
        elif not current.machine_token_hash:
            # The one exception to create-only above: a row from before this
            # column existed has no hash to preserve, so filling it in is not
            # overwriting anything the operator or the API decided.
            current.machine_token_hash = hash_token(executor.machine_token)
        # Issue #73 Stage 2: every registry executor gets a Bridge Node row.
        # `0009_control_plane.sql` seeded one per executor that existed at
        # migration time; without this call, an executor added to
        # `registry.json` afterwards would have no node and be invisible to
        # the fleet surface. See `ensure_node_for_executor`'s docstring.
        await ensure_node_for_executor(session, current)
    for project in projects:
        current = await session.get(ProjectModel, project.project_id)
        if current is None:
            config_json = json.dumps(project.model_dump(mode="json"), ensure_ascii=True)
            session.add(
                ProjectModel(
                    id=project.project_id,
                    name=project.name,
                    path=project.path,
                    enabled=project.enabled,
                    config_json=config_json,
                )
            )
        # else: create-only (issue #76) — a project already in the database
        # keeps whatever it currently says; the file only ever seeds it once.
    await session.commit()


async def list_executors(session: AsyncSession) -> list[ExecutorModel]:
    result = await session.execute(select(ExecutorModel).order_by(ExecutorModel.id))
    return list(result.scalars())


async def list_projects(session: AsyncSession) -> list[ProjectModel]:
    result = await session.execute(select(ProjectModel).order_by(ProjectModel.id))
    return list(result.scalars())


async def list_projects_for_executor(session: AsyncSession, executor_id: str) -> list[ProjectModel]:
    executor = await session.get(ExecutorModel, executor_id)
    if executor is None:
        raise ValueError("unknown_executor")
    metadata = json.loads(executor.metadata_json)
    allowed = metadata.get("allowed_projects", [])
    if not allowed:
        return []
    result = await session.execute(select(ProjectModel).where(ProjectModel.id.in_(allowed)).order_by(ProjectModel.id))
    return list(result.scalars())


def _project_query(
    *, project_ids: list[str] | None, search: str | None, enabled: bool | None
):
    """The shared filter for the project listing endpoints, unpaginated.

    `list_projects_page` (cursor-paginated, for the common case) and
    `list_projects_filtered` (unpaginated, for the `attention` filter — see its
    docstring) both build on this so the two cannot drift on what "matching"
    means.
    """
    statement = select(ProjectModel)
    if project_ids is not None:
        if not project_ids:
            return None
        statement = statement.where(ProjectModel.id.in_(project_ids))
    if search:
        pattern = f"%{search.strip().lower()}%"
        statement = statement.where(
            or_(func.lower(ProjectModel.id).like(pattern), func.lower(ProjectModel.name).like(pattern))
        )
    if enabled is not None:
        statement = statement.where(ProjectModel.enabled == enabled)
    return statement


async def list_projects_page(
    session: AsyncSession,
    *,
    project_ids: list[str] | None,
    search: str | None = None,
    enabled: bool | None = None,
    after: str | None = None,
    limit: int = 50,
) -> list[ProjectModel]:
    """Projects the caller may see, ordered by id, over-fetched by one.

    `ProjectModel` carries no creation timestamp, so `id` — unique and stable —
    is the only sortable, cursor-safe ordering available. Same over-fetch
    contract as `list_tasks_page`: callers read `limit + 1` rows so `hasMore` is
    authoritative without a second COUNT.
    """
    statement = _project_query(project_ids=project_ids, search=search, enabled=enabled)
    if statement is None:
        return []
    if after is not None:
        statement = statement.where(ProjectModel.id > after)
    statement = statement.order_by(ProjectModel.id.asc()).limit(limit + 1)
    result = await session.execute(statement)
    return list(result.scalars())


async def list_projects_filtered(
    session: AsyncSession,
    *,
    project_ids: list[str] | None,
    search: str | None = None,
    enabled: bool | None = None,
) -> list[ProjectModel]:
    """Every matching project, ordered by id, with no page limit.

    Used only for the `attention` filter (`gateway/app/api/routes/projects.py`).
    "Needs attention" is derived from executor liveness and pending-decision
    counts, neither of which is a stored, indexable column — so it cannot be
    pushed into the `WHERE` clause `list_projects_page` uses for everything
    else. The registry this reads is operator-curated and expected to hold at
    most a few hundred rows, so computing the derived field for every candidate
    and paginating the result in Python is the honest trade here, not a
    scalability promise.
    """
    statement = _project_query(project_ids=project_ids, search=search, enabled=enabled)
    if statement is None:
        return []
    statement = statement.order_by(ProjectModel.id.asc())
    result = await session.execute(statement)
    return list(result.scalars())


async def get_project_for_caller(
    session: AsyncSession, project_id: str, project_ids: list[str] | None
) -> ProjectModel | None:
    """A project the caller may see, or None.

    None covers "does not exist" and "not yours" alike, same rule
    `get_task_for_projects` applies: the caller turns both into `not_found`,
    because a `403` would confirm the identifier exists to someone who was not
    given it.
    """
    project = await session.get(ProjectModel, project_id)
    if project is None:
        return None
    if project_ids is not None and project_id not in project_ids:
        return None
    return project


async def executors_by_project(
    session: AsyncSession, project_ids: list[str] | None = None
) -> dict[str, list[ExecutorModel]]:
    """`{project_id: [executors allowed to run it]}`, ordered by executor id.

    The reverse of `list_projects_for_executor`: that one reads one executor's
    `allowed_projects` from its metadata, this reads every executor's metadata
    once and groups by the project ids found there. There is no join table —
    the allowlist lives inside `ExecutorModel.metadata_json` — so this loads
    every executor and filters in Python; the executor registry is
    operator-curated and small, so one pass over all of it is cheaper than one
    query per project. `project_ids=None` groups every project any executor
    names; passing a list restricts the grouping to those ids without changing
    the one query executed.
    """
    executors = await list_executors(session)
    wanted = set(project_ids) if project_ids is not None else None
    grouped: dict[str, list[ExecutorModel]] = {}
    for executor in executors:
        for project_id in json.loads(executor.metadata_json).get("allowed_projects", []):
            if wanted is not None and project_id not in wanted:
                continue
            grouped.setdefault(project_id, []).append(executor)
    return grouped


async def executors_allowing_project(session: AsyncSession, project_id: str) -> list[ExecutorModel]:
    """Executors whose allowlist names this one project. See `executors_by_project`."""
    grouped = await executors_by_project(session, [project_id])
    return grouped.get(project_id, [])


async def project_task_counts(
    session: AsyncSession, project_ids: list[str] | None
) -> dict[str, dict[str, int]]:
    """Per-project task/session and durable mission counts.

    Returns `{project_id: {"total": n, "pendingDecisions": n, "activeMissions": n}}`.
    A project absent from tasks/missions entirely is simply absent from the returned
    dict — callers default to zero.
    """
    if project_ids is not None and not project_ids:
        return {}
    statement = select(TaskModel.project_id, TaskModel.state, func.count(TaskModel.id)).group_by(
        TaskModel.project_id, TaskModel.state
    )
    if project_ids is not None:
        statement = statement.where(TaskModel.project_id.in_(project_ids))
    result = await session.execute(statement)
    counts: dict[str, dict[str, int]] = {}
    for project_id, state, count in result.all():
        bucket = counts.setdefault(project_id, {"total": 0, "pendingDecisions": 0, "activeMissions": 0})
        bucket["total"] += count
        if state == TaskState.AWAITING_APPROVAL.value:
            bucket["pendingDecisions"] += count
    mission_statement = (
        select(MissionModel.project_id, MissionModel.state, func.count(MissionModel.id))
        .group_by(MissionModel.project_id, MissionModel.state)
    )
    if project_ids is not None:
        mission_statement = mission_statement.where(MissionModel.project_id.in_(project_ids))
    mission_result = await session.execute(mission_statement)
    for project_id, state, count in mission_result.all():
        bucket = counts.setdefault(project_id, {"total": 0, "pendingDecisions": 0, "activeMissions": 0})
        if state not in {MissionState.COMPLETED.value, MissionState.FAILED.value, MissionState.CANCELLED.value}:
            bucket["activeMissions"] += count
    return counts


async def latest_project_activity_at(session: AsyncSession, project_id: str) -> datetime | None:
    """The most recent task creation time for a project, or None if it has none."""
    result = await session.execute(
        select(func.max(TaskModel.created_at)).where(TaskModel.project_id == project_id)
    )
    return result.scalar_one_or_none()


async def get_task(session: AsyncSession, task_id: str) -> TaskModel | None:
    return await session.get(TaskModel, task_id)


async def list_recent_tasks(session: AsyncSession, limit: int = 20, states: list[str] | None = None) -> list[TaskModel]:
    """`states` narrows to a caller-given set of `TaskState` values.

    WK-20260830-chatgpt-entry-provider-and-delivery: this is what lets "what
    finished since I last asked" (a ChatGPT scheduled Task's poll surface,
    council finding F27's email being the other half) be one call instead of
    listing everything and filtering client-side.
    """
    statement = select(TaskModel).order_by(TaskModel.created_at.desc()).limit(limit)
    if states:
        statement = statement.where(TaskModel.state.in_(states))
    result = await session.execute(statement)
    return list(result.scalars())


async def effective_task_modes(
    session: AsyncSession, executor: ExecutorModel, project: ProjectModel
) -> frozenset[TaskMode]:
    """The task modes `executor` may actually run on `project`, right now.

    Issue #73 Stage 4 (the authorization plane's enforcement half). This is
    the ONLY place that decides the answer -- `create_task` calls it at
    exactly the spot its own inline check used to live, and nothing else
    replicates this rule. Three steps, in order:

    1. `base` = `project.config_json["allowed_modes"]`, the pre-#73 project
       setting, parsed exactly as `create_task` always parsed it (an unknown
       string is ignored rather than raised on, the same forward-compatible
       posture `capabilities_to_modes` takes on an unknown capability).
    2. No row in `workspace_bindings` for `(executor.node_id, project.id)` --
       this pair has never gone through discovery adoption -- returns `base`
       unchanged. Not a grace period: a pair that never adopts stays exactly
       as permissive as it always was, FOREVER. This is the same guarantee
       `migrations/0009_control_plane.sql` wrote down in prose ("access
       continues flowing through the pre-existing `allowed_projects`") and
       Stage 3 relied on without ever having to enforce it -- Stage 4 is the
       first code that actually reads `project_authorizations`, so this is
       the first place that guarantee has to be code rather than a comment.
    3. A binding exists: the answer narrows to `base & capabilities_to_modes(
       ...)` of the pair's ACTIVE (`revoked_at is null`) `project_
       authorizations` row. No row at all -- adopted but never authorized --
       intersects with the empty set: adoption alone grants nothing (#73:
       "adoption does not automatically grant every operational capability").

    Never widens what `allowed_modes` already permits -- the intersection can
    only shrink `base`, never grow past it. A project's own `allowed_modes`
    stays the outer bound it always was; `project_authorizations` can only
    take away from it, per node.
    """
    project_config = json.loads(project.config_json)
    base: set[TaskMode] = set()
    for value in project_config.get("allowed_modes", []):
        try:
            base.add(TaskMode(value))
        except ValueError:
            continue

    binding = (
        (
            await session.execute(
                select(WorkspaceBindingModel).where(
                    WorkspaceBindingModel.node_id == executor.node_id,
                    WorkspaceBindingModel.project_id == project.id,
                )
            )
        )
        .scalars()
        .first()
    )
    if binding is None:
        return frozenset(base)

    authorization = (
        (
            await session.execute(
                select(ProjectAuthorizationModel).where(
                    ProjectAuthorizationModel.node_id == executor.node_id,
                    ProjectAuthorizationModel.project_id == project.id,
                    ProjectAuthorizationModel.revoked_at.is_(None),
                )
            )
        )
        .scalars()
        .first()
    )
    if authorization is None:
        return frozenset()

    granted = capabilities_to_modes(json.loads(authorization.capabilities_json or "[]"))
    return frozenset(base) & granted


async def require_active_node_project_authorization(
    session: AsyncSession,
    executor: ExecutorModel,
    project: ProjectModel,
    mode: TaskMode,
) -> None:
    """Fail closed for an explicitly Node-directed task submission.

    Legacy submissions intentionally retain ``effective_task_modes``'s no-binding
    compatibility behavior. A conversational request that names a Node is a new,
    stronger contract: the selected Node/Project pair must have a currently active
    workspace binding and an active capability grant for the requested mode.
    """
    binding = (
        (
            await session.execute(
                select(WorkspaceBindingModel).where(
                    WorkspaceBindingModel.node_id == executor.node_id,
                    WorkspaceBindingModel.project_id == project.id,
                )
            )
        )
        .scalars()
        .first()
    )
    if binding is None:
        raise ValueError(f"workspace_binding_required:{project.id}:{executor.node_id}")
    if binding.state != BindingState.ACTIVE.value:
        raise ValueError(
            f"workspace_binding_inactive:{project.id}:{executor.node_id}:{binding.state}"
        )

    authorizations = list(
        (
            await session.execute(
                select(ProjectAuthorizationModel)
                .where(
                    ProjectAuthorizationModel.node_id == executor.node_id,
                    ProjectAuthorizationModel.project_id == project.id,
                )
                .order_by(ProjectAuthorizationModel.granted_at.desc())
            )
        ).scalars()
    )
    authorization = next(
        (row for row in authorizations if row.revoked_at is None),
        None,
    )
    if authorization is None:
        reason = "project_authorization_revoked" if authorizations else "project_authorization_required"
        raise ValueError(f"{reason}:{project.id}:{executor.node_id}")

    granted_modes = capabilities_to_modes(
        json.loads(authorization.capabilities_json or "[]")
    )
    if mode not in granted_modes:
        raise ValueError(
            f"capability_not_authorized_for_mode:{project.id}:{executor.node_id}:{mode.value}"
        )


async def _record_mission_event(
    session: AsyncSession,
    mission_id: str,
    event_type: str,
    *,
    state: str | None = None,
    task_id: str | None = None,
    actor_id: str | None = None,
    payload: dict | None = None,
) -> None:
    session.add(
        MissionEventModel(
            id=str(uuid4()),
            mission_id=mission_id,
            event_type=event_type,
            state=state,
            task_id=task_id,
            actor_id=actor_id,
            payload_json=json.dumps(payload or {}, ensure_ascii=True),
            created_at=datetime.now(timezone.utc),
        )
    )


async def append_mission_event(
    session: AsyncSession,
    mission_id: str,
    event_type: str,
    *,
    state: str | None = None,
    task_id: str | None = None,
    actor_id: str | None = None,
    payload: dict | None = None,
) -> None:
    await _record_mission_event(
        session,
        mission_id,
        event_type,
        state=state,
        task_id=task_id,
        actor_id=actor_id,
        payload=payload,
    )


async def transition_mission_state(
    session: AsyncSession,
    mission: MissionModel,
    target_state: str,
    *,
    task_id: str | None = None,
    actor_id: str | None = None,
    event_type: str = "mission.state_changed",
    payload: dict | None = None,
) -> MissionModel:
    assert_legal_transition(mission.state, target_state)
    now = datetime.now(timezone.utc)
    mission.state = target_state
    mission.updated_at = now
    mission.revision += 1
    if target_state == MissionState.RUNNING.value and mission.started_at is None:
        mission.started_at = now
    if target_state in TERMINAL_MISSION_STATES:
        mission.completed_at = now
        mission.final_outcome = target_state
    await _record_mission_event(
        session,
        mission.id,
        event_type,
        state=mission.state,
        task_id=task_id,
        actor_id=actor_id,
        payload=payload,
    )
    return mission


async def _create_mission_for_request(
    session: AsyncSession,
    request: SubmitTaskRequest,
    *,
    mission_id: str,
    initial_state: str,
    requested_by_user_id: str | None,
    requested_by_email: str | None,
) -> MissionModel:
    now = datetime.now(timezone.utc)
    policy = evaluate_task_policy(request)
    mission = MissionModel(
        id=mission_id,
        project_id=request.project_id,
        objective=request.instruction,
        source_ref=request.issue_ref,
        requested_mode=request.mode.value,
        requested_policy=policy.level.value,
        selected_executor_id=request.executor_id,
        selected_engine=request.engine.value,
        state=initial_state,
        priority=request.priority.value,
        run_when_available=request.run_when_available,
        expires_at=_as_utc(request.expires_at),
        timeout_seconds=request.timeout_seconds,
        delivery_json=request.delivery.model_dump_json() if request.delivery is not None else None,
        created_at=now,
        updated_at=now,
        requested_by_user_id=requested_by_user_id,
        requested_by_email=requested_by_email,
        revision=1,
    )
    session.add(mission)
    await _record_mission_event(
        session,
        mission.id,
        "mission.created",
        state=mission.state,
        actor_id=requested_by_user_id,
        payload={"project_id": request.project_id, "mode": request.mode.value, "engine": request.engine.value},
    )
    return mission


async def _attach_attempt_to_mission(
    session: AsyncSession,
    mission: MissionModel,
    task: TaskModel,
    *,
    reason: str,
    actor_id: str | None = None,
) -> MissionAttemptModel:
    current = await session.execute(
        select(func.max(MissionAttemptModel.attempt_number)).where(MissionAttemptModel.mission_id == mission.id)
    )
    attempt_number = int(current.scalar_one_or_none() or 0) + 1
    attempt = MissionAttemptModel(
        id=str(uuid4()),
        mission_id=mission.id,
        task_id=task.id,
        attempt_number=attempt_number,
        reason=reason,
        created_at=datetime.now(timezone.utc),
    )
    task.mission_id = mission.id
    mission.active_task_id = task.id
    mission.selected_executor_id = task.executor_id
    mission.selected_engine = task.engine
    mission.updated_at = datetime.now(timezone.utc)
    mission.revision += 1
    session.add(attempt)
    await _record_mission_event(
        session,
        mission.id,
        "mission.attempt_created",
        state=mission.state,
        task_id=task.id,
        actor_id=actor_id,
        payload={"attemptNumber": attempt_number, "reason": reason},
    )
    return attempt


async def create_task(
    session: AsyncSession,
    request: SubmitTaskRequest,
    executor_online: bool,
    continue_session_id: str | None = None,
    requested_by_user_id: str | None = None,
    requested_by_email: str | None = None,
    can_approve_push: bool = False,
    require_active_binding: bool = False,
    mission_id: str | None = None,
    attempt_reason: str = "initial",
    commit: bool = True,
) -> TaskModel:
    """Create a task and its mission.

    A caller holding a transaction may create a read-only task and its
    idempotency record together by passing commit=False.
    """
    if not commit and (
        not session.in_transaction()
        or not require_active_binding
        or request.mode != TaskMode.ANALYZE
        or request.delivery is not None
    ):
        raise ValueError("transactional_task_requires_bound_analysis")
    executor = await session.get(ExecutorModel, request.executor_id)
    if executor is None or not executor.enabled:
        raise ValueError("unknown_or_disabled_executor")
    project = await session.get(ProjectModel, request.project_id)
    if project is None or not project.enabled:
        raise ValueError("unknown_or_disabled_project")
    executor_metadata = json.loads(executor.metadata_json)
    if request.project_id not in executor_metadata.get("allowed_projects", []):
        raise ValueError("project_not_allowed_for_executor")
    if require_active_binding:
        await require_active_node_project_authorization(
            session,
            executor,
            project,
            request.mode,
        )
    project_config = json.loads(project.config_json)
    if request.mode not in await effective_task_modes(session, executor, project):
        raise ValueError("mode_not_allowed_for_project")
    if request.timeout_seconds > int(project_config.get("max_timeout_seconds", request.timeout_seconds)):
        raise ValueError("timeout_exceeds_project_limit")
    policy = evaluate_task_policy(request)
    state = TaskState.QUEUED if executor_online else TaskState.WAITING_EXECUTOR
    if not executor_online and not request.run_when_available:
        raise ValueError("executor_offline")
    # `request.expires_at` is aware when it comes from validated API/MCP
    # input, but `continue_codex_session` (gateway/app/mcp/server.py) forwards
    # `parent.expires_at` straight from a DB row — naive under SQLite despite
    # the column being `DateTime(timezone=True)` (issue #23). `_as_utc` is the
    # same normalization already applied to this exact field a few lines down
    # (`is_task_expired`, `decide_task_approval`, and the two credential-purge
    # spots below), so `create_task` defends itself the same way instead of
    # trusting every caller to pre-normalize. Normalized once and reused for
    # the stored value too, not just this comparison, so a row this function
    # writes is never itself the naive one a later caller has to defend
    # against.
    expires_at = _as_utc(request.expires_at)
    if expires_at <= datetime.now(timezone.utc):
        raise ValueError("task_already_expired")
    push_preauthorized = "push_preauthorized_by_request" in policy.reasons
    # WK-20260830-chatgpt-entry-provider-and-delivery: a request whose OWN
    # `delivery` block asks for a pushable branch lands here as SENSITIVE
    # (`shared.policy.evaluate_task_policy`'s `delivery_requests_push`
    # clause), and `policy.approved` may already read `True` when it also
    # qualified for `push_preauthorized_by_request`. That is deliberately NOT
    # allowed to skip this function creating the row as `AWAITING_APPROVAL`
    # the same way any other SENSITIVE task would be: pre-authorization is
    # resolved through the real `decide_task_approval` call below, in the
    # SAME transaction, so it produces the same `task.approval_decision`
    # audit event, the same `policy_level` column, and the same visibility on
    # `/api/v1/decisions` a human's `approve_codex_task` call would -- never a
    # shortcut that skips creating the record in the first place. Only
    # `can_approve_push` (the caller's own approval authority, e.g.
    # `principal.can_approve_sensitive`) decides whether that resolution
    # happens automatically below or waits for a human's real
    # `approve_codex_task` call -- pre-authorization is not a way to skip who
    # is allowed to grant it.
    if not policy.approved or push_preauthorized:
        state = TaskState.AWAITING_APPROVAL
    mission_state = mission_state_from_task_state(state.value)
    task_id = str(uuid4())
    if mission_id is not None:
        mission = await session.get(MissionModel, mission_id)
        if mission is None:
            raise ValueError("unknown_mission")
        if mission.project_id != request.project_id:
            raise ValueError("mission_project_mismatch")
        await transition_mission_state(
            session,
            mission,
            mission_state,
            actor_id=requested_by_user_id,
            event_type="mission.replanned",
            payload={"attempt_reason": attempt_reason},
        )
    else:
        mission = await _create_mission_for_request(
            session,
            request,
            mission_id=task_id,
            initial_state=mission_state,
            requested_by_user_id=requested_by_user_id,
            requested_by_email=requested_by_email,
        )
    task = TaskModel(
        id=task_id,
        mission_id=mission.id,
        executor_id=request.executor_id,
        project_id=request.project_id,
        instruction=request.instruction,
        mode=request.mode.value,
        state=state.value,
        priority=request.priority.value,
        run_when_available=request.run_when_available,
        expires_at=expires_at,
        timeout_seconds=request.timeout_seconds,
        created_at=datetime.now(timezone.utc),
        requested_by_user_id=requested_by_user_id,
        requested_by_email=requested_by_email,
        correlation_id=str(uuid4()),
        session_id=continue_session_id,
        engine=request.engine.value,
        issue_ref=request.issue_ref,
        delivery_json=request.delivery.model_dump_json() if request.delivery is not None else None,
        approval_state=policy.level.value if state == TaskState.AWAITING_APPROVAL else None,
        # Same condition as `approval_state` above, on purpose (issue #6): a task
        # that never needed a decision has no risk level to report on the
        # decisions API. Unlike `approval_state`, this is never overwritten once
        # a decision is made — see the column's comment in `models/entities.py`.
        policy_level=policy.level.value if state == TaskState.AWAITING_APPROVAL else None,
    )
    session.add(task)
    await _attach_attempt_to_mission(
        session,
        mission,
        task,
        reason=attempt_reason,
        actor_id=requested_by_user_id,
    )
    await record_event(
        session,
        "task",
        task.id,
        "task.created",
        {
            "state": task.state,
            "policy_level": policy.level.value,
            "requested_by_user_id": requested_by_user_id,
            "requested_by_email": requested_by_email,
        },
    )
    if not commit:
        await session.flush()
        return task
    await session.commit()
    await session.refresh(task)
    # The pre-authorization IS an approval -- so it is resolved through the
    # same audited path a human's `approve_codex_task` call uses
    # (`decide_task_approval`), not by skipping approval outright. This gets
    # `task.approval_decision`, `approval_state` and the actor trail for free
    # from code already tested, and the decision shows up on
    # `/api/v1/decisions` like any other one (WK-20260830, plan §1C).
    if push_preauthorized and can_approve_push and task.state == TaskState.AWAITING_APPROVAL.value:
        task = await decide_task_approval(
            session,
            task.id,
            ApprovalDecision.APPROVED,
            reason=f"pre-authorized in request by {requested_by_email or requested_by_user_id or 'unknown'}",
        )
        await record_event(
            session,
            "task",
            task.id,
            "task.push_preauthorized",
            {
                "actor_id": requested_by_user_id,
                "actor_email": requested_by_email,
                "branch": request.delivery.branch if request.delivery else None,
                "base_branch": request.delivery.base_branch if request.delivery else None,
                "remote": request.delivery.remote if request.delivery else None,
            },
        )
        await session.commit()
        await session.refresh(task)
    return task


async def retry_mission(
    session: AsyncSession,
    mission_id: str,
    *,
    executor_online: bool,
    reason: str = "retry",
    requested_by_user_id: str | None = None,
    requested_by_email: str | None = None,
) -> TaskModel:
    mission = await session.get(MissionModel, mission_id)
    if mission is None:
        raise ValueError("unknown_mission")
    if await worker_correlation_for_task(session, mission.active_task_id or mission.id) is not None:
        raise ValueError("worker_mission_retry_not_supported")
    if mission.selected_executor_id is None:
        raise ValueError("mission_has_no_executor")
    expires_at = mission.expires_at
    if expires_at is None or _as_utc(expires_at) <= datetime.now(timezone.utc):
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(7200, 2 * int(mission.timeout_seconds or 3600)))
    delivery = DeliveryRequest.model_validate_json(mission.delivery_json) if mission.delivery_json else None
    task = await create_task(
        session,
        SubmitTaskRequest(
            executor_id=mission.selected_executor_id,
            project_id=mission.project_id,
            instruction=mission.objective,
            mode=TaskMode(mission.requested_mode),
            timeout_seconds=int(mission.timeout_seconds or 3600),
            priority=TaskPriority(mission.priority),
            run_when_available=mission.run_when_available,
            expires_at=expires_at,
            engine=AgentEngine(mission.selected_engine or "codex"),
            issue_ref=mission.source_ref,
            delivery=delivery,
        ),
        executor_online=executor_online,
        requested_by_user_id=requested_by_user_id or mission.requested_by_user_id,
        requested_by_email=requested_by_email or mission.requested_by_email,
        mission_id=mission.id,
        attempt_reason=reason,
    )
    return task


async def mark_executor_connected(session: AsyncSession, executor_id: str, connected: bool) -> None:
    executor = await session.get(ExecutorModel, executor_id)
    if executor is None:
        raise ValueError("unknown_executor")
    executor.connected = connected
    executor.last_seen_at = datetime.now(timezone.utc)
    await session.commit()


def executor_is_live(
    executor: ExecutorModel, *, now: datetime | None = None, grace_seconds: int | None = None
) -> bool:
    """Whether an executor should be presented as connected right now.

    `ExecutorModel.connected` is set `True` on HELLO/heartbeat and `False` on a
    graceful disconnect (`AgentHub.register`/`unregister`), but an abrupt
    process kill on the executor side runs neither: no heartbeat arrives, and
    nothing ever flips the column back. A gateway that just booted has an empty
    in-memory `AgentHub`, so it cannot tell "no one is connected" from "I do not
    know yet" by asking the hub — and the raw column alone would report that
    project healthy forever.

    `last_seen_at` is refreshed on every HELLO and heartbeat, so staleness is a
    fact this can check without owning the socket: a dead executor's timestamp
    stops advancing and ages out here on its own, bounded by
    `settings.reconnect_grace_seconds` (default 120s — eight times the agent's
    15s heartbeat interval, `docs/architecture.md`).

    Used by the projects dashboard (issue #5) to compute project health. Not
    applied to the existing MCP `executor_status`/`list_executors` tools, which
    still read the raw column — retrofitting an already-shipped, unrelated
    surface is out of this issue's scope.
    """
    if not executor.connected or executor.last_seen_at is None:
        return False
    from gateway.app.core.config import settings

    grace = settings.reconnect_grace_seconds if grace_seconds is None else grace_seconds
    now = now or datetime.now(timezone.utc)
    return (now - _as_utc(executor.last_seen_at)) <= timedelta(seconds=grace)


async def ensure_node_for_executor(session: AsyncSession, executor: ExecutorModel) -> NodeModel:
    """The Bridge Node bound to `executor`, creating and binding one if needed.

    `migrations/0009_control_plane.sql` seeded a node 1:1 for every executor
    that existed *at migration time* and backfilled `executors.node_id` for
    all of them. An executor added to `registry.json` afterwards has no such
    row -- `upsert_registry` calls this for every executor on every reload so
    a node added later is never invisible to the fleet surface (issue #73).

    Mirrors exactly what that migration did for the rows it seeded: the
    node's id is the executor's id, `display_name` and `enabled` start as the
    executor's own. Idempotent -- an executor whose `node_id` is already set
    returns that node unchanged, and calling this twice for the same executor
    creates nothing the second time.

    Does not commit. Callers (`upsert_registry`, `record_node_announcement`)
    commit their own transaction; this only stages the insert/association so
    it composes inside either one without an extra round trip.
    """
    if executor.node_id is not None:
        node = await session.get(NodeModel, executor.node_id)
        if node is not None:
            return node
    node = await session.get(NodeModel, executor.id)
    if node is None:
        node = NodeModel(
            id=executor.id,
            display_name=executor.display_name,
            enabled=executor.enabled,
            created_at=datetime.now(timezone.utc),
        )
        session.add(node)
    executor.node_id = node.id
    return node


async def record_node_announcement(
    session: AsyncSession,
    executor: ExecutorModel,
    announcement: NodeAnnouncement,
    *,
    now: datetime | None = None,
) -> NodeModel:
    """Persist a HELLO's `NodeAnnouncement` onto the node bound to `executor`.

    This is an OBSERVATION, never a grant. It never touches `enabled`,
    `health_reason`, or any row in `project_authorizations` -- issue #73 is
    explicit that "a node cannot grant itself project authorization merely by
    reporting a discovery", and those three are exactly the columns/tables an
    operator (or a standing discovery-root grant) writes, not the node itself.

    `capabilities_json` stores the announcement's `capabilities`, `engines`,
    `max_concurrent_tasks` and `discovery_root_count` as one JSON object --
    matching `NodeModel.capabilities_json`'s existing shape, no migration
    needed. `capabilities_observed_at` is set to `now` so staleness can be
    derived at read time the same way `executor_is_live` derives connection
    staleness from `last_seen_at`.
    """
    node = await ensure_node_for_executor(session, executor)
    now = now or datetime.now(timezone.utc)
    node.os = announcement.os
    node.arch = announcement.arch
    node.agent_version = announcement.agent_version
    node.capabilities_json = json.dumps(
        {
            "capabilities": [capability.value for capability in announcement.capabilities],
            "engines": [engine.model_dump(mode="json") for engine in announcement.engines],
            "max_concurrent_tasks": announcement.max_concurrent_tasks,
            "discovery_root_count": announcement.discovery_root_count,
        },
        ensure_ascii=True,
    )
    node.capabilities_observed_at = now
    await session.commit()
    await session.refresh(node)
    return node


async def record_discovery_report(
    session: AsyncSession,
    executor: ExecutorModel,
    report: DiscoveryReport,
    *,
    now: datetime | None = None,
) -> None:
    """Persist one root's `DiscoveryReport` into `discovered_resources` -- and nothing else.

    Issue #73 Stage 3. This is what makes "the node proposes, the panel
    adopts" true by CONSTRUCTION rather than by convention: this function
    never imports, queries for write, or assigns to
    `ProjectAuthorizationModel`, `ProjectModel`, or `WorkspaceBindingModel`.
    A node reporting a directory can therefore never, through this code path,
    grant itself -- or anything else -- capability over it. See
    `tests/unit/test_discovery_store.py::
    test_record_discovery_report_never_writes_authorization_or_projects` for
    the property this preserves, not just the intent.

    Reconciliation, scoped to `(node.id, "project", report.root_path)` --
    everything this node has ever reported for THIS root, never another root
    or another node's rows. Matched by `resource_path` (the candidate's raw
    path), never by the `resource_key` column: since
    `migrations/0014_discovery_resource_key_hash.sql`, `resource_key` is
    `hash_resource_key(resource_path)` -- a fixed-width lookup key, not
    identity itself. Matching on the hash would work too (it is
    deterministic), but matching on the path is what lets a pre-0013 row --
    whose `resource_key` the migration deliberately left as the old raw path,
    see that file's own comment -- still be found and self-healed the first
    time its node reports it again, rather than read as "new" and duplicated:

    * a `resource_path` not seen before is INSERTed with `state=DISCOVERED`,
      `first_seen_at=last_seen_at=now`, `resource_key=hash_resource_key(path)`;
    * a `resource_path` already on file has its `evidence_json`,
      `last_seen_at` and `resource_key` refreshed (the last one is a no-op for
      an already-migrated row and a repair for one that is not), and its
      `state` is left exactly as it is -- a repeated observation is not a new
      operator decision, so an `ADOPTED` or `AUTHORIZED` row must not regress
      to `DISCOVERED` just because the node reconnected and reported the same
      directory again (`docs/control-plane.md`);
    * a row for THIS root that is NOT in the current report, and whose state
      is not `DENIED`, becomes `STALE` -- last observed, not currently seen;
    * `DENIED` is a standing operator decision and is never written to by
      observation, in either direction: a denied candidate does not regress
      to the adoption queue on reconnect (`docs/control-plane.md`: "candidato
      recusado volta à fila de adoção a cada reconexão" is exactly the bug
      this refusal prevents), and it does not have its evidence (or
      `resource_key`) refreshed either -- the row simply stops moving once an
      operator has decided;
    * a `STALE` row that reappears in a report does not default back to
      `DISCOVERED` if the operator's earlier decision on it is still on
      file -- see `_revive_stale_discovery_row`.

    Batched, not one round trip per candidate: ONE `select` loads every
    existing row for this `(node_id, root_path)` up front, the loop below
    only mutates ORM objects in memory (`session.add`/attribute assignment,
    neither of which issues SQL by itself), and there is exactly ONE
    `commit`. A report of 247 candidates -- the real root that motivated this
    work -- costs one query and one commit, not 247 of either.
    """
    node = await ensure_node_for_executor(session, executor)
    now = now or datetime.now(timezone.utc)

    existing = list(
        (
            await session.execute(
                select(DiscoveredResourceModel).where(
                    DiscoveredResourceModel.node_id == node.id,
                    DiscoveredResourceModel.kind == "project",
                    DiscoveredResourceModel.root_path == report.root_path,
                )
            )
        ).scalars()
    )
    by_path = {row.resource_path: row for row in existing if row.resource_path is not None}
    reported_paths: set[str] = set()

    for candidate in report.candidates:
        reported_paths.add(candidate.resource_key)
        row = by_path.get(candidate.resource_key)
        if row is not None and row.state == DiscoveredState.DENIED.value:
            # A denial is the operator's decision, not a fact the node can
            # overwrite by continuing to see the directory. Skipped entirely
            # -- not even evidence/last_seen_at/resource_key move -- so a
            # denied row stops changing the moment it is denied.
            continue

        evidence = json.dumps(
            {
                "suggested_project_id": candidate.suggested_project_id,
                "suggested_name": candidate.suggested_name,
                "remote_url": candidate.remote_url,
                "head": candidate.head,
                "dirty": candidate.dirty,
            },
            ensure_ascii=True,
        )

        if row is None:
            session.add(
                DiscoveredResourceModel(
                    id=str(uuid4()),
                    node_id=node.id,
                    kind="project",
                    resource_key=hash_resource_key(candidate.resource_key),
                    resource_path=candidate.resource_key,
                    evidence_json=evidence,
                    state=DiscoveredState.DISCOVERED.value,
                    root_path=report.root_path,
                    first_seen_at=now,
                    last_seen_at=now,
                )
            )
            continue

        row.evidence_json = evidence
        row.last_seen_at = now
        # Self-heals a pre-0013 row (whose `resource_key` the migration left
        # as the raw path) the moment its node reports it again -- a no-op
        # assignment for a row already on the hash.
        row.resource_key = hash_resource_key(candidate.resource_key)
        if row.state == DiscoveredState.STALE.value:
            await _revive_stale_discovery_row(session, row)
        # Any other state (DISCOVERED/ADOPTED/AUTHORIZED) stays exactly as it
        # is -- see this function's own docstring.

    for row in existing:
        if row.resource_path in reported_paths:
            continue
        if row.state == DiscoveredState.DENIED.value:
            continue
        row.state = DiscoveredState.STALE.value

    await session.commit()


async def _revive_stale_discovery_row(session: AsyncSession, row: DiscoveredResourceModel) -> None:
    """What a `STALE` row becomes when the node reports it again.

    Not unconditionally `DISCOVERED`: if the operator had already adopted or
    authorized this resource before the node stopped reporting it, that
    decision must survive the gap, not be forgotten because the row briefly
    went `STALE`. `row.project_id` is set by `adopt_discovered_resource`
    below, never by `record_discovery_report` or anything else this function
    is reached from -- reporting a directory again cannot, by itself, make
    this function's second branch (an active authorization) reachable; that
    still requires the human adoption path to have run first.
    """
    if row.project_id is None:
        row.state = DiscoveredState.DISCOVERED.value
        return
    authorization = (
        (
            await session.execute(
                select(ProjectAuthorizationModel).where(
                    ProjectAuthorizationModel.node_id == row.node_id,
                    ProjectAuthorizationModel.project_id == row.project_id,
                    ProjectAuthorizationModel.revoked_at.is_(None),
                )
            )
        )
        .scalars()
        .first()
    )
    row.state = (
        DiscoveredState.AUTHORIZED.value if authorization is not None else DiscoveredState.ADOPTED.value
    )


# --------------------------------------------------------------------------
# Adoption: the node proposes (above), a human decides (below)
# --------------------------------------------------------------------------
#
# Issue #73 Stage 3, adoption half (WK-20260902-gh73-discovery-adoption).
# `record_discovery_report` above writes only `discovered_resources` -- by
# construction, per its own docstring. Everything below is the other half:
# the only code in this module that may turn a `discovered_resources` row
# into a `ProjectModel`, a `WorkspaceBindingModel`, a `ScmAssociationModel`,
# or a `ProjectAuthorizationModel`. Both functions are called exclusively
# from `gateway/app/api/routes/discovery.py`'s `adopt`/`deny` routes, which
# require `permissions.NODES_DISCOVERIES_DECIDE` -- an administrative scope
# that only `gateway/app/api/auth.py:current_principal` can grant, and that
# function resolves ONLY an OAuth access token (`store.get_oauth_access_token`).
# The executor WebSocket (`gateway/app/main.py:agent_ws`) authenticates with a
# `machine_token` instead, checked in `main.py` directly and never turned
# into an `AuthenticatedPrincipal` -- there is no code path from a connected
# node's credential to either function below. Issue #73: "a node cannot grant
# itself project authorization merely by reporting a discovery" -- this is
# where a human does, and only a human can reach it
# (`tests/unit/test_discovery_store.py::
# test_a_matching_auto_authorize_root_grants_nothing_from_a_report_alone`,
# `tests/integration/test_discovery_routes.py::
# test_a_principal_without_the_administrative_scope_cannot_adopt`).


async def list_discovered_resources_page(
    session: AsyncSession,
    node_id: str,
    *,
    state: str | None = None,
    after: str | None = None,
    limit: int = 50,
) -> list[DiscoveredResourceModel]:
    """One node's discovered candidates, ordered by id, over-fetched by one.

    Cursor-paginated -- unlike `list_nodes`, whose own docstring argues the
    fleet is small and operator-curated. That argument does not extend here:
    a single real operator root has reported 247 candidates in one scan
    (`docs/control-plane.md`), which is exactly the case `list_nodes` does
    not have to handle and this one must.

    `id` (a uuid4 assigned at insert) is the cursor key for the same reason
    `list_projects_page` cursors on `ProjectModel.id`: it is unique and
    stable. `last_seen_at` was considered and rejected -- it moves every time
    a node rescans, which would let a page boundary drift out from under a
    client mid-list, the same hazard that ordering choice avoids elsewhere in
    this module.
    """
    statement = select(DiscoveredResourceModel).where(DiscoveredResourceModel.node_id == node_id)
    if state is not None:
        statement = statement.where(DiscoveredResourceModel.state == state)
    if after is not None:
        statement = statement.where(DiscoveredResourceModel.id > after)
    statement = statement.order_by(DiscoveredResourceModel.id.asc()).limit(limit + 1)
    result = await session.execute(statement)
    return list(result.scalars())


async def get_discovered_resource(session: AsyncSession, resource_id: str) -> DiscoveredResourceModel | None:
    return await session.get(DiscoveredResourceModel, resource_id)


async def _allow_project_on_node_executor(
    session: AsyncSession,
    *,
    node_id: str,
    project_id: str,
) -> None:
    """Make an adopted project dispatchable through this node's executor.

    `WorkspaceBindingModel` is the source of truth for where the project lives
    on a node, but `create_task` still retains the pre-control-plane executor
    `allowed_projects` gate for compatibility. Adoption is the operator action
    that says "this node may operate this project", so it must update both
    surfaces atomically; otherwise Control can show an adopted/authorized
    project that MCP still refuses as not onboarded.
    """
    result = await session.execute(select(ExecutorModel).where(ExecutorModel.node_id == node_id))
    executor = result.scalars().first()
    if executor is None:
        return
    metadata = json.loads(executor.metadata_json or "{}")
    allowed = list(metadata.get("allowed_projects") or [])
    if project_id in allowed:
        return
    allowed.append(project_id)
    metadata["allowed_projects"] = allowed
    executor.metadata_json = json.dumps(metadata, ensure_ascii=True)


async def _matching_discovery_root(
    session: AsyncSession, node_id: str, root_path: str | None
) -> DiscoveryRoot | None:
    """The operator's `DiscoveryRoot` entry for `root_path`, if this node's
    executor registration names one.

    Matched by exact string equality, never resolved -- `DiscoveryRoot`'s own
    docstring: the gateway cannot see the node's disk, so it has no path to
    canonicalize against. `None` covers every reason there is nothing to
    grant: no executor bound to this node, no `discovery_roots` entry at all,
    or an entry whose `path` string does not literally match `root_path`.
    """
    if root_path is None:
        return None
    executor = (
        (await session.execute(select(ExecutorModel).where(ExecutorModel.node_id == node_id)))
        .scalars()
        .first()
    )
    if executor is None:
        return None
    registration = ExecutorRegistration.model_validate(json.loads(executor.metadata_json))
    for root in registration.discovery_roots:
        if root.path == root_path:
            return root
    return None


async def _grant_project_authorization(
    session: AsyncSession,
    *,
    node_id: str,
    project_id: str,
    capabilities: list[Capability],
    origin: str,
    now: datetime,
) -> None:
    """Merge `capabilities`, from `origin`, into the standing authorization
    row for `(node_id, project_id)`.

    `project_authorizations_node_project_idx` allows exactly one non-revoked
    row per `(node_id, project_id)` -- so a discovery root's `auto_authorize`
    and an operator's explicit `grant_capabilities`, both applying in the
    same `adopt_discovered_resource` call, cannot become two rows; they merge
    into one. `granted_by` is a `;`-joined set of origins for exactly that
    reason: it is the only place provenance lives, and a single string
    column must not silently lose one origin because the other also applied
    in the same call (`docs/control-plane.md`: "granted_by distingue
    root-config:<path> de operator:<user_id>" -- distinguishes, not
    replaces). Capabilities only ever grow here; nothing in this function
    revokes -- revocation has no caller in this PR.
    """
    if not capabilities:
        return
    existing = (
        (
            await session.execute(
                select(ProjectAuthorizationModel).where(
                    ProjectAuthorizationModel.node_id == node_id,
                    ProjectAuthorizationModel.project_id == project_id,
                    ProjectAuthorizationModel.revoked_at.is_(None),
                )
            )
        )
        .scalars()
        .first()
    )
    wanted = {capability.value for capability in capabilities}
    if existing is None:
        session.add(
            ProjectAuthorizationModel(
                id=str(uuid4()),
                node_id=node_id,
                project_id=project_id,
                capabilities_json=json.dumps(sorted(wanted)),
                granted_by=origin,
                granted_at=now,
            )
        )
        return
    current = set(json.loads(existing.capabilities_json or "[]"))
    existing.capabilities_json = json.dumps(sorted(current | wanted))
    origins = set(existing.granted_by.split(";")) if existing.granted_by else set()
    origins.add(origin)
    existing.granted_by = ";".join(sorted(origins))


# --------------------------------------------------------------------------
# The explicit operator surface: `POST .../authorize` and `.../revoke`
# (issue #73 Stage 4, WK-20260902-gh73-authorization-plane). Unlike
# `_grant_project_authorization` above -- adoption's own MERGE-only helper,
# called with an `origin` that is itself provenance -- these two are the
# route-level primitives behind a direct, explicit grant/revoke: an operator
# stating the authorization they want *now*, not adding to whatever
# accumulated from a discovery root or an earlier adoption. That is why
# `grant_project_authorization` OVERWRITES `capabilities_json`/`granted_by`/
# `granted_at` rather than merging them.
# --------------------------------------------------------------------------


async def grant_project_authorization(
    session: AsyncSession,
    *,
    node_id: str,
    project_id: str,
    capabilities: list[Capability],
    granted_by: str,
    now: datetime | None = None,
) -> ProjectAuthorizationModel:
    """Get-or-create the standing authorization row for `(node_id, project_id)`.

    `project_authorizations_node_project_idx` still allows exactly one
    non-revoked row per pair, so a row that exists but is revoked is
    REACTIVATED in place (`revoked_at` cleared, `capabilities_json`/
    `granted_by`/`granted_at` overwritten) rather than a second row being
    inserted -- the table holds the pair's CURRENT authorization, never a
    history of grants. The full history of every grant and revoke lives in
    `audit_events` via `record_event` (this function's own call below), the
    same place every other lifecycle in this codebase keeps its history
    instead of the row it acts on.

    Does not validate that `node_id`/`project_id` exist -- the route layer
    does that (404 before this is ever called), the same division of labor
    `adopt_discovered_resource`'s own callers already follow.
    """
    now = now or datetime.now(timezone.utc)
    existing = (
        (
            await session.execute(
                select(ProjectAuthorizationModel).where(
                    ProjectAuthorizationModel.node_id == node_id,
                    ProjectAuthorizationModel.project_id == project_id,
                )
            )
        )
        .scalars()
        .first()
    )
    capability_values = sorted({capability.value for capability in capabilities})
    if existing is None:
        row = ProjectAuthorizationModel(
            id=str(uuid4()),
            node_id=node_id,
            project_id=project_id,
            capabilities_json=json.dumps(capability_values),
            granted_by=granted_by,
            granted_at=now,
        )
        session.add(row)
    else:
        row = existing
        row.capabilities_json = json.dumps(capability_values)
        row.granted_by = granted_by
        row.granted_at = now
        row.revoked_at = None
    await record_event(
        session,
        "project_authorization",
        row.id,
        "project_authorization.granted",
        {
            "node_id": node_id,
            "project_id": project_id,
            "capabilities": capability_values,
            "granted_by": granted_by,
        },
    )
    await session.commit()
    await session.refresh(row)
    return row


async def revoke_project_authorization(
    session: AsyncSession,
    *,
    node_id: str,
    project_id: str,
    revoked_by: str,
    now: datetime | None = None,
) -> ProjectAuthorizationModel | None:
    """Revoke the ACTIVE authorization row for `(node_id, project_id)`, if any.

    Returns `None` when there is no active row to revoke -- the route layer
    turns that into `404`, the same "do not confirm what the caller cannot
    see" posture `routes/nodes.py` and `routes/discovery.py` already
    document, extended here to "there is nothing to revoke" rather than "the
    node/project themselves are unknown" (those are checked separately,
    before this is ever called).

    The row is marked revoked, never deleted -- `effective_task_modes`
    (`gateway/app/services/store.py`) already treats `revoked_at is not
    null` as "no capability", and `grant_project_authorization` above already
    knows how to reactivate this exact row, so deleting it would only lose
    the `granted_by`/`granted_at` provenance for no enforcement benefit.
    """
    now = now or datetime.now(timezone.utc)
    existing = (
        (
            await session.execute(
                select(ProjectAuthorizationModel).where(
                    ProjectAuthorizationModel.node_id == node_id,
                    ProjectAuthorizationModel.project_id == project_id,
                    ProjectAuthorizationModel.revoked_at.is_(None),
                )
            )
        )
        .scalars()
        .first()
    )
    if existing is None:
        return None
    existing.revoked_at = now
    await record_event(
        session,
        "project_authorization",
        existing.id,
        "project_authorization.revoked",
        {"node_id": node_id, "project_id": project_id, "revoked_by": revoked_by},
    )
    await session.commit()
    await session.refresh(existing)
    return existing


async def adopt_discovered_resource(
    session: AsyncSession,
    resource_id: str,
    *,
    project_id: str | None,
    new_project_id: str | None,
    new_project_name: str | None,
    grant_capabilities: list[Capability],
    actor_user_id: str,
    now: datetime | None = None,
) -> DiscoveredResourceModel:
    """Adopt one discovered candidate: bind it to a project and, when either

    a matching `auto_authorize` discovery root or an explicit
    `grant_capabilities` applies, grant capability too.

    Exactly one of `project_id` (reuse an existing project) or
    `new_project_id`/`new_project_name` (create one) must be given -- the
    route layer's request model enforces "one of `project_id` or
    `new_project`", so by the time this runs the pair is either both `None`
    or both set. Re-checked here anyway (`DiscoveryAdoptionError`) because
    the guard belongs on the operation, not the caller
    (`gateway/app/services/issue_types.py:IssuePlanningError`'s own
    docstring makes the same argument).

    Only `row.state in DECIDABLE_DISCOVERY_STATES` (`DISCOVERED`/`STALE`) may
    be adopted -- an already `ADOPTED`/`AUTHORIZED`/`DENIED` row is a
    standing decision, and adopting it again would either silently duplicate
    the `WorkspaceBindingModel`/`ScmAssociationModel` it already produced or
    silently overwrite a `DENIED` an operator chose deliberately. Calling
    this twice on the same row raises `ValueError("discovered_resource_not_
    decidable")` on the second call, which is what actually keeps a
    double-adopt from duplicating anything -- not a defensive check inside
    the write itself.

    Reusing `project_id` for a project this node has already bound (a second
    candidate adopted into a project the first one already created here, or
    literally the same candidate's earlier successful adoption) updates the
    existing `WorkspaceBindingModel`/`ScmAssociationModel`/
    `ProjectAuthorizationModel` rows rather than inserting siblings --
    required by the unique indexes those tables already carry
    (`workspace_bindings_node_project_idx`, `scm_associations_project_remote_
    idx`, `project_authorizations_node_project_idx`), not merely convenient.

    `ProjectModel.path`, for a NEWLY created project, is set to the
    candidate's own `resource_path`: the field is deprecated as authoritative
    the moment a `WorkspaceBindingModel` exists (`docs/control-plane.md`,
    "O que a 0009 deliberadamente não faz"), but it is `NOT NULL` and a
    project created by adoption has no `registry.json` entry to have set it
    instead -- leaving it empty would be a gratuitous difference from every
    project this codebase has created so far, for no reader's benefit.
    """
    now = now or datetime.now(timezone.utc)
    row = await session.get(DiscoveredResourceModel, resource_id)
    if row is None:
        raise ValueError("discovered_resource_not_found")
    if row.state not in DECIDABLE_DISCOVERY_STATES:
        raise ValueError("discovered_resource_not_decidable")
    if (project_id is None) == (new_project_id is None):
        raise DiscoveryAdoptionError(
            "project_id",
            "exactly_one_required",
            "Provide exactly one of project_id or new_project.",
        )

    if project_id is not None:
        project = await session.get(ProjectModel, project_id)
        if project is None:
            raise DiscoveryAdoptionError(
                "project_id", "not_found", f"No such project: {project_id!r}."
            )
    else:
        conflict = await session.get(ProjectModel, new_project_id)
        if conflict is not None:
            raise DiscoveryAdoptionError(
                "new_project.project_id",
                "already_exists",
                f"Project {new_project_id!r} already exists; pass project_id to reuse it.",
            )
        project_config = ProjectRegistration(
            project_id=new_project_id,
            name=new_project_name or new_project_id,
            path=row.resource_path or "",
        )
        project = ProjectModel(
            id=new_project_id,
            name=new_project_name or new_project_id,
            path=row.resource_path or "",
            enabled=True,
            config_json=project_config.model_dump_json(),
        )
        session.add(project)

    evidence = json.loads(row.evidence_json or "{}")
    remote_url = evidence.get("remote_url")

    binding = (
        (
            await session.execute(
                select(WorkspaceBindingModel).where(
                    WorkspaceBindingModel.node_id == row.node_id,
                    WorkspaceBindingModel.project_id == project.id,
                )
            )
        )
        .scalars()
        .first()
    )
    if binding is None:
        session.add(
            WorkspaceBindingModel(
                id=str(uuid4()),
                node_id=row.node_id,
                project_id=project.id,
                local_path=row.resource_path or "",
                head=evidence.get("head"),
                dirty=evidence.get("dirty"),
                state=BindingState.ACTIVE.value,
                last_scan_at=row.last_seen_at,
                created_at=now,
                updated_at=now,
            )
        )
    else:
        binding.local_path = row.resource_path or binding.local_path
        binding.head = evidence.get("head")
        binding.dirty = evidence.get("dirty")
        binding.state = BindingState.ACTIVE.value
        binding.last_scan_at = row.last_seen_at
        binding.updated_at = now

    await _allow_project_on_node_executor(session, node_id=row.node_id, project_id=project.id)

    if remote_url:
        # Deduplicated by `(project_id, provider)`, not by `(project_id,
        # remote_url)`. Two reasons, and the first is a hard one: issue #79's
        # `0016_forge_binding.sql` added a UNIQUE index on exactly that pair,
        # so a second `github` row for the same project is now an
        # IntegrityError rather than a duplicate. The second is semantic --
        # the same repository is reachable by several URL spellings
        # (`https://…/x.git`, `git@github.com:…`), so matching on the string
        # would have created "duplicates" that were never distinct anyway.
        #
        # An existing row is left ALONE. `bind_project_forge` writes
        # `confidence` `declared`/`confirmed` -- a human said which repository
        # this project belongs to -- and an observation must never quietly
        # downgrade that to `observed`, nor rewrite a `remote_url` a person
        # chose. Discovery only fills the gap where nobody has spoken yet.
        association = (
            (
                await session.execute(
                    select(ScmAssociationModel).where(
                        ScmAssociationModel.project_id == project.id,
                        ScmAssociationModel.provider == "github",
                    )
                )
            )
            .scalars()
            .first()
        )
        if association is None:
            session.add(
                ScmAssociationModel(
                    id=str(uuid4()),
                    project_id=project.id,
                    provider="github",
                    remote_url=remote_url,
                    confidence="observed",
                    created_at=now,
                    updated_at=now,
                )
            )

    matched_root = await _matching_discovery_root(session, row.node_id, row.root_path)
    if matched_root is not None and matched_root.auto_authorize:
        await _grant_project_authorization(
            session,
            node_id=row.node_id,
            project_id=project.id,
            capabilities=matched_root.auto_authorize,
            origin=f"root-config:{matched_root.path}",
            now=now,
        )
    if grant_capabilities:
        await _grant_project_authorization(
            session,
            node_id=row.node_id,
            project_id=project.id,
            capabilities=grant_capabilities,
            origin=f"operator:{actor_user_id}",
            now=now,
        )

    authorized = (
        (
            await session.execute(
                select(ProjectAuthorizationModel).where(
                    ProjectAuthorizationModel.node_id == row.node_id,
                    ProjectAuthorizationModel.project_id == project.id,
                    ProjectAuthorizationModel.revoked_at.is_(None),
                )
            )
        )
        .scalars()
        .first()
    )
    row.project_id = project.id
    row.state = DiscoveredState.AUTHORIZED.value if authorized is not None else DiscoveredState.ADOPTED.value
    row.decided_by = f"operator:{actor_user_id}"
    row.decided_at = now

    await record_event(
        session,
        "discovered_resource",
        row.id,
        "discovery.adopted",
        {"actor_id": actor_user_id, "project_id": project.id, "node_id": row.node_id},
    )
    await session.commit()
    await session.refresh(row)
    return row


async def deny_discovered_resource(
    session: AsyncSession,
    resource_id: str,
    *,
    actor_user_id: str,
    now: datetime | None = None,
) -> DiscoveredResourceModel:
    """Refuse one discovered candidate. See `DECIDABLE_DISCOVERY_STATES` --

    only a `DISCOVERED`/`STALE` row may be denied; an already-decided row
    (including an already-`DENIED` one) is a conflict, not a silent no-op.
    """
    now = now or datetime.now(timezone.utc)
    row = await session.get(DiscoveredResourceModel, resource_id)
    if row is None:
        raise ValueError("discovered_resource_not_found")
    if row.state not in DECIDABLE_DISCOVERY_STATES:
        raise ValueError("discovered_resource_not_decidable")
    row.state = DiscoveredState.DENIED.value
    row.decided_by = f"operator:{actor_user_id}"
    row.decided_at = now
    await record_event(
        session, "discovered_resource", row.id, "discovery.denied", {"actor_id": actor_user_id}
    )
    await session.commit()
    await session.refresh(row)
    return row


async def list_nodes(session: AsyncSession) -> list[tuple[NodeModel, ExecutorModel | None]]:
    """Every Bridge Node, ordered by id, paired with the executor bound to it.

    The executor is what `health` is derived from at the route layer
    (`store.executor_is_live` for liveness, `executor.last_seen_at` for
    "ever seen") -- neither lives on `NodeModel` itself, the same separation
    `NodeModel`'s own docstring draws between the node (machine and
    capabilities) and the executor (the authenticated connection). Two
    queries total, not one per node: the fleet is operator-curated and small,
    the same reasoning `executors_by_project` documents for grouping in
    Python rather than joining in SQL.
    """
    nodes = list((await session.execute(select(NodeModel).order_by(NodeModel.id))).scalars())
    executors = list(
        (await session.execute(select(ExecutorModel).where(ExecutorModel.node_id.isnot(None)))).scalars()
    )
    by_node_id = {executor.node_id: executor for executor in executors}
    return [(node, by_node_id.get(node.id)) for node in nodes]


async def get_node(session: AsyncSession, node_id: str) -> tuple[NodeModel, ExecutorModel | None] | None:
    """One Bridge Node and its bound executor, or None if the node does not exist.

    See `list_nodes` for why the executor travels alongside the node.
    """
    node = await session.get(NodeModel, node_id)
    if node is None:
        return None
    executor = (
        (await session.execute(select(ExecutorModel).where(ExecutorModel.node_id == node_id)))
        .scalars()
        .first()
    )
    return node, executor


# --------------------------------------------------------------------------
# Node enrollment — issue #76 (minimal cut)
# --------------------------------------------------------------------------


async def create_node_invite(
    session: AsyncSession,
    *,
    token: str,
    created_by: str,
    display_name_hint: str | None,
    ttl_seconds: int,
) -> NodeInviteModel:
    """Issue a bearer enrollment invite. Only `hash_token(token)` is stored.

    The caller (`POST /api/v1/nodes/invite`) holds `token` for exactly as long
    as it takes to put it in the HTTP response body; nothing here, and
    nothing this function calls, writes it anywhere else — not `audit_events`,
    not a log line. Decision #1 of issue #76: the invite is a bearer secret
    protected by its short TTL, not by binding it to a claimed machine
    identity.
    """
    invite = NodeInviteModel(
        id=str(uuid4()),
        token_hash=hash_token(token),
        created_by=created_by,
        created_at=datetime.now(timezone.utc),
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds),
        display_name_hint=display_name_hint,
    )
    session.add(invite)
    await record_event(
        session,
        "node_invite",
        invite.id,
        "node_invite.created",
        {"created_by": created_by, "display_name_hint": display_name_hint},
    )
    await session.commit()
    await session.refresh(invite)
    return invite


async def enroll_node(
    session: AsyncSession,
    *,
    invite_token: str,
    display_name: str,
    machine_token: str,
) -> tuple[NodeModel, ExecutorModel] | None:
    """Redeem `invite_token`: create the Executor+Node it authorizes.

    Returns `None` when the invite may not be used — unknown, already
    consumed, or expired — and does not say which. Same three-way refusal as
    `consume_oauth_authorization_code`: telling them apart would tell a
    probing, unauthenticated caller (this endpoint has no principal — the
    node presenting the invite has no credential yet) whether a guessed token
    was ever real.

    The new node's id is generated here, never taken from the caller: this
    endpoint is unauthenticated by design (decision #2 — gated by the invite,
    not by a principal), so accepting a caller-chosen id would let anyone
    holding a live invite collide with, and overwrite, an existing node's row
    the moment `session.add` runs into the same primary key.

    Atomic with consuming the invite: the invite is marked consumed and the
    executor/node rows are added in the same transaction, so a failure
    between the two cannot leave a consumed invite with nothing enrolled, and
    cannot leave an enrolled node whose invite looks unused.
    """
    result = await session.execute(
        select(NodeInviteModel).where(NodeInviteModel.token_hash == hash_token(invite_token))
    )
    invite = result.scalar_one_or_none()
    if invite is None or invite.consumed_at is not None:
        return None
    if _as_utc(invite.expires_at) <= datetime.now(timezone.utc):
        return None

    node_id = str(uuid4())
    now = datetime.now(timezone.utc)
    executor = ExecutorModel(
        id=node_id,
        display_name=display_name,
        enabled=True,
        connected=False,
        # No `machine_token` key: this executor was never seeded from
        # `registry.json`, so there is no clear-text copy to carry — only the
        # hash below, which is what `agent_ws` actually authenticates
        # against. `allowed_projects` starts empty; issue #76 does not touch
        # project authorization (`project_authorizations`, issue #73), which
        # is granted separately after the node connects.
        metadata_json=json.dumps({"allowed_projects": [], "max_concurrent_tasks": 1}, ensure_ascii=True),
        machine_token_hash=hash_token(machine_token),
        node_id=node_id,
    )
    node = NodeModel(
        id=node_id,
        display_name=display_name,
        enabled=True,
        admission_state="enrolled",
        created_at=now,
    )
    # Claiming the invite is a conditional UPDATE, not a field assignment on
    # the row read above. Between that read and this write, a second request
    # holding the same token can read the same unconsumed invite; assigning
    # `consumed_at` would let both commit, and one single-use invite would
    # mint two nodes with two valid machine tokens. `WHERE consumed_at IS
    # NULL` makes exactly one of them win, and the loser sees the same
    # undifferentiated refusal an expired or unknown token gets.
    claim = await session.execute(
        update(NodeInviteModel)
        .where(NodeInviteModel.id == invite.id, NodeInviteModel.consumed_at.is_(None))
        .values(consumed_at=now, consumed_by_node_id=node_id)
    )
    if claim.rowcount != 1:
        await session.rollback()
        return None

    session.add(executor)
    session.add(node)
    await record_event(
        session,
        "node",
        node_id,
        "node.enrolled",
        {"display_name": display_name, "invite_id": invite.id},
    )
    await session.commit()
    await session.refresh(executor)
    await session.refresh(node)
    return node, executor


async def revoke_node(session: AsyncSession, node_id: str) -> NodeModel | None:
    """Revoke `node_id`'s credential. Returns `None` if the node does not exist.

    Sets `admission_state="revoked"` and `enabled=False` on **both** the node
    and its bound executor — not the node alone. `/agent/ws` gates the
    handshake on `NodeModel.admission_state`, but `create_task` gates task
    submission on `ExecutorModel.enabled` (`create_task`, above); leaving the
    executor's own `enabled` untouched would let new work keep being assigned
    to a node this call just revoked, right up until it next tried to
    connect.

    Does **not** close a live socket or touch the node's local checkouts
    (decision #4) — those are the caller's job: `gateway/app/api/routes/
    enrollment.py`'s revoke endpoint calls `AgentHub.force_close` in the same
    request, right after this commits, so a connection that was live when
    revoke was requested cannot outlive the decision. This function alone
    only prevents the *next* handshake and the *next* dispatch from
    succeeding; without the hub call, revoking would be decorative for
    anyone already connected.
    """
    node = await session.get(NodeModel, node_id)
    if node is None:
        return None
    node.admission_state = "revoked"
    node.enabled = False
    executor = (
        (await session.execute(select(ExecutorModel).where(ExecutorModel.node_id == node_id)))
        .scalars()
        .first()
    )
    if executor is not None:
        executor.enabled = False
    await record_event(session, "node", node_id, "node.revoked", {})
    await session.commit()
    await session.refresh(node)
    return node
async def count_decidable_discovered_resources(session: AsyncSession, node_id: str) -> int:
    """How many of `node_id`'s discovered resources are awaiting an operator

    decision right now -- issue #73 Stage 5 (CodexBridge Control), the
    fleet list's "candidates pending decision" count. Reuses
    `DECIDABLE_DISCOVERY_STATES` (`discovery_types.py`), the one place
    "pending" is already defined for `adopt`/`deny` -- a second, ad hoc
    definition in the UI layer is exactly the template-side recomputation
    `docs/control-plane.md` and this PR's own brief warn against. A single
    `COUNT`, not a fetch-and-len: the fleet list renders one row per node and
    cannot afford `N` full row fetches to show `N` badges.
    """
    result = await session.execute(
        select(func.count())
        .select_from(DiscoveredResourceModel)
        .where(
            DiscoveredResourceModel.node_id == node_id,
            DiscoveredResourceModel.state.in_(DECIDABLE_DISCOVERY_STATES),
        )
    )
    return int(result.scalar_one())


async def list_active_authorizations_for_node(
    session: AsyncSession, node_id: str
) -> list[ProjectAuthorizationModel]:
    """Every non-revoked `project_authorizations` row for `node_id`.

    Display-only, for the Control node-detail screen's authorization section
    (issue #73 Stage 5): an operator deciding whether to grant or revoke a
    capability needs to see what is granted today, the same way
    `effective_task_modes` reads this table to decide what a dispatch may do
    -- this is the read half of that table, never a second writer. Ordered by
    `project_id` so repeated renders of the same node produce a stable list.
    """
    result = await session.execute(
        select(ProjectAuthorizationModel)
        .where(
            ProjectAuthorizationModel.node_id == node_id,
            ProjectAuthorizationModel.revoked_at.is_(None),
        )
        .order_by(ProjectAuthorizationModel.project_id)
    )
    return list(result.scalars().all())


async def list_adopted_project_ids_for_node(
    session: AsyncSession, node_id: str
) -> list[str]:
    """Project ids adopted on a node, without loading candidate details."""
    result = await session.execute(
        select(DiscoveredResourceModel.project_id)
        .where(
            DiscoveredResourceModel.node_id == node_id,
            DiscoveredResourceModel.project_id.is_not(None),
            DiscoveredResourceModel.state.in_(("adopted", "authorized")),
        )
        .distinct()
        .order_by(DiscoveredResourceModel.project_id)
    )
    return [project_id for (project_id,) in result.all() if project_id]


async def get_project_names(session: AsyncSession, project_ids: list[str]) -> dict[str, str]:
    """`{project_id: name}` for the given ids, silently dropping unknown ones.

    Display-only helper for Control (issue #73 Stage 5): a discovered
    resource or an authorization row carries a `project_id`, never a name,
    and `ProjectModel.name` is the only field of `ProjectModel` this surface
    may show -- `ProjectModel.path` is the exact filesystem-path trap
    `docs/api/README.md` ("Fields that must never ship") names, so this
    selects `id`/`name` only, never the ORM row itself.
    """
    if not project_ids:
        return {}
    result = await session.execute(
        select(ProjectModel.id, ProjectModel.name).where(ProjectModel.id.in_(project_ids))
    )
    return {row.id: row.name for row in result.all()}


async def next_dispatchable_task(session: AsyncSession, executor_id: str) -> TaskModel | None:
    now = datetime.now(timezone.utc)
    result = await session.execute(
        select(TaskModel)
        .where(TaskModel.executor_id == executor_id)
        .where(TaskModel.state.in_([TaskState.QUEUED.value, TaskState.WAITING_EXECUTOR.value]))
        .where(TaskModel.expires_at > now)
        .order_by(TaskModel.created_at.asc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def update_task_state(session: AsyncSession, task_id: str, state: TaskState, error: str | None = None) -> TaskModel:
    task = await session.get(TaskModel, task_id)
    if task is None:
        raise ValueError("unknown_task")
    previous_state = task.state
    task.state = state.value
    if state == TaskState.RUNNING:
        task.started_at = datetime.now(timezone.utc)
    if state in {TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELLED, TaskState.EXPIRED, TaskState.LOST}:
        task.completed_at = datetime.now(timezone.utc)
    if error:
        task.last_error = error
    task.revision += 1
    await record_event(session, "task", task.id, "task.state_changed", {"state": task.state, "error": error})
    if task.mission_id:
        mission = await session.get(MissionModel, task.mission_id)
        if mission is not None and mission.active_task_id == task.id:
            mission_target = mission_state_from_task_state(task.state)
            if error:
                mission.last_error = error
            await transition_mission_state(
                session,
                mission,
                mission_target,
                task_id=task.id,
                event_type="mission.state_changed",
                payload={"task_state": task.state, "previous_task_state": previous_state, "error": error},
            )
    await session.commit()
    await session.refresh(task)
    return task


async def append_log(session: AsyncSession, task_id: str, offset: int, stream: str, line: str,
                     *, lifecycle_event: str | None = None) -> None:
    session.add(
        TaskLogModel(
            task_id=task_id,
            offset=offset,
            stream=stream,
            line=line,
            created_at=datetime.now(timezone.utc),
        )
    )
    if isinstance(lifecycle_event, str) and lifecycle_event in EXECUTION_LIFECYCLE_STAGES:
        task = await session.get(TaskModel, task_id)
        if task and task.mission_id and task.delivery_json and task.mode in ("edit", "implement"):
            await _record_mission_event(session, task.mission_id, "task.execution_lifecycle",
                                        task_id=task_id, payload={"stage": lifecycle_event})
    await session.commit()


async def decide_task_approval(
    session: AsyncSession,
    task_id: str,
    decision: ApprovalDecision,
    reason: str | None = None,
) -> TaskModel:
    task = await session.get(TaskModel, task_id)
    if task is None:
        raise ValueError("unknown_task")
    if task.state != TaskState.AWAITING_APPROVAL.value:
        raise ValueError("task_not_awaiting_approval")
    task.approval_state = decision.value
    task.approval_reason = reason
    if decision == ApprovalDecision.APPROVED:
        task.state = TaskState.WAITING_EXECUTOR.value
    else:
        task.state = TaskState.CANCELLED.value
        task.completed_at = datetime.now(timezone.utc)
    task.revision += 1
    await record_event(
        session,
        "task",
        task.id,
        "task.approval_decision",
        {"decision": decision.value, "reason": reason, "state": task.state},
    )
    if task.mission_id:
        mission = await session.get(MissionModel, task.mission_id)
        if mission is not None and mission.active_task_id == task.id:
            await transition_mission_state(
                session,
                mission,
                mission_state_from_task_state(task.state),
                task_id=task.id,
                event_type="mission.approval_decision",
                payload={"decision": decision.value, "reason": reason, "task_state": task.state},
            )
    await session.commit()
    await session.refresh(task)
    return task


# --------------------------------------------------------------------------
# Forge operations -- issue #80/#79, WK-20260902-forge-wiring-and-gate (PR B3)
#
# A deliberately SEPARATE approval path from `create_task`/`decide_task_approval`
# above, not a reuse of them. See `gateway/app/models/entities.py::ForgeOperationModel`'s
# docstring for the reasoning against folding this into `TaskModel`, and this
# work's own commit message for the fuller writeup. What IS shared with the
# task path: the vocabulary (`ApprovalDecision`, the same "awaiting_approval
# born SENSITIVE, resolved by a human" shape `create_task`/`decide_task_approval`
# already established for issue #6) -- an operator who has approved or rejected
# a task decision before sees the same shape here, never a third semantics.
#
# `shared.policy.forge_operation_policy_level` is the other half of the gate
# these two functions enforce: it returns SENSITIVE for every write kind,
# unconditionally, with no field anywhere that can change that -- so
# `create_forge_operation` below has no equivalent of `create_task`'s
# `push_preauthorized`/`can_approve_push` branch, on purpose. A forge write
# ALWAYS starts `awaiting_approval`; the only way out is a real human
# decision through `decide_forge_operation`.
# --------------------------------------------------------------------------

FORGE_OPERATION_DECIDABLE_STATE = "awaiting_approval"

# `ApprovalDecision` value -> the `forge_operations.state` it resolves to.
# `REVISION_REQUESTED` gets its own terminal value rather than collapsing
# into `rejected`, the same distinction `ApprovalDecision`'s own docstring
# draws for `TaskModel` ("tell an operator 'send this back for changes' apart
# from 'this will not run'") -- even though, like there, this protocol has no
# message that reopens a forge operation for editing, so both still just stop.
_FORGE_DECISION_TO_STATE: dict[ApprovalDecision, str] = {
    ApprovalDecision.APPROVED: "approved",
    ApprovalDecision.REJECTED: "rejected",
    ApprovalDecision.REVISION_REQUESTED: "revision_requested",
}


async def create_forge_operation(
    session: AsyncSession,
    *,
    executor_id: str,
    project_id: str,
    operation: ForgeOperationRequest,
    requested_by_user_id: str | None = None,
    requested_by_email: str | None = None,
) -> ForgeOperationModel:
    """Creates a forge operation row, gated exactly like `create_task` gates a

    sensitive task -- same checks, same audit shape, different table. A write
    (`forge_operation_policy_level(operation.kind) is SENSITIVE`) is born
    `awaiting_approval`; a read (`issue_list`) is born `approved` -- ready to
    dispatch immediately, because `shared.policy.forge_operation_policy_level`
    never gates it at all.
    """
    executor = await session.get(ExecutorModel, executor_id)
    if executor is None or not executor.enabled:
        raise ValueError("unknown_or_disabled_executor")
    project = await session.get(ProjectModel, project_id)
    if project is None or not project.enabled:
        raise ValueError("unknown_or_disabled_project")
    executor_metadata = json.loads(executor.metadata_json)
    if project_id not in executor_metadata.get("allowed_projects", []):
        raise ValueError("project_not_allowed_for_executor")

    level = forge_operation_policy_level(operation.kind)
    state = FORGE_OPERATION_DECIDABLE_STATE if level == PolicyLevel.SENSITIVE else "approved"

    row = ForgeOperationModel(
        id=str(uuid4()),
        project_id=project_id,
        executor_id=executor_id,
        kind=operation.kind.value,
        repo_identity=operation.repo_identity,
        payload_json=operation.model_dump_json(),
        state=state,
        requested_by_user_id=requested_by_user_id,
        requested_by_email=requested_by_email,
        created_at=datetime.now(timezone.utc),
    )
    session.add(row)
    await record_event(
        session,
        "forge_operation",
        row.id,
        "forge_operation.created",
        {
            "state": row.state,
            "policy_level": level.value,
            "kind": row.kind,
            "repo_identity": row.repo_identity,
            "requested_by_user_id": requested_by_user_id,
            "requested_by_email": requested_by_email,
        },
    )
    await session.commit()
    await session.refresh(row)
    return row


async def get_forge_operation(session: AsyncSession, operation_id: str) -> ForgeOperationModel | None:
    return await session.get(ForgeOperationModel, operation_id)


async def decide_forge_operation(
    session: AsyncSession,
    operation_id: str,
    decision: ApprovalDecision,
    reason: str | None = None,
) -> ForgeOperationModel:
    """The human decision a forge write is born waiting for. Mirrors

    `decide_task_approval`'s shape (same precondition, same audit event
    style) without sharing its table or its dispatch side effect: approving
    here only flips `state` to `approved` -- it is `AgentHub.dispatch_forge_operation`,
    called separately, that actually sends the `FORGE_OPERATION` envelope,
    the same separation `decide_task_approval`/`hub.dispatch_available` have
    for tasks (`gateway/app/api/routes/decisions.py:_resolve` is what glues
    them there; nothing in this PR adds that glue at the route level -- see
    this work's own commit message).
    """
    row = await session.get(ForgeOperationModel, operation_id)
    if row is None:
        raise ValueError("unknown_forge_operation")
    if row.state != FORGE_OPERATION_DECIDABLE_STATE:
        raise ValueError("forge_operation_not_awaiting_approval")
    row.approval_reason = reason
    row.state = _FORGE_DECISION_TO_STATE[decision]
    if row.state != "approved":
        row.resolved_at = datetime.now(timezone.utc)
    row.revision += 1
    await record_event(
        session,
        "forge_operation",
        row.id,
        "forge_operation.approval_decision",
        {"decision": decision.value, "reason": reason, "state": row.state},
    )
    await session.commit()
    await session.refresh(row)
    return row


async def mark_forge_operation_dispatched(session: AsyncSession, operation_id: str) -> ForgeOperationModel:
    """Flips an `approved` forge operation to `dispatched`. The gate itself:

    raises rather than flipping a row that is not `approved`, so a caller
    cannot send a `FORGE_OPERATION` envelope by construction unless a human
    (or, for a read, nobody -- see `create_forge_operation`) already put this
    row in the one state that means "safe to run". Called by
    `AgentHub.dispatch_forge_operation` AFTER it has already confirmed the
    executor is connected -- so a row never reads `dispatched` while no
    envelope was actually sent.
    """
    row = await session.get(ForgeOperationModel, operation_id)
    if row is None:
        raise ValueError("unknown_forge_operation")
    if row.state != "approved":
        raise ValueError("forge_operation_not_approved")
    row.state = "dispatched"
    row.revision += 1
    await record_event(
        session,
        "forge_operation",
        row.id,
        "forge_operation.dispatched",
        {"executor_id": row.executor_id},
    )
    await session.commit()
    await session.refresh(row)
    return row


async def resolve_forge_operation(session: AsyncSession, operation_id: str, outcome: dict) -> ForgeOperationModel:
    """Resolves a forge operation from its `FORGE_OPERATION_RESULT` outcome

    (`agent.codex_bridge_agent.forge.base.ForgeOutcome.to_dict()`). `state`
    becomes `completed` when the executor reports `outcome == "succeeded"`,
    `failed` for `"refused"`/`"skipped"`/anything else -- the same two-way
    split `store_result` draws for a task's `final_state`, just against the
    forge vocabulary instead of `TaskState`.
    """
    row = await session.get(ForgeOperationModel, operation_id)
    if row is None:
        raise ValueError("unknown_forge_operation")
    row.result_json = json.dumps(outcome, ensure_ascii=True)
    row.state = "completed" if outcome.get("outcome") == "succeeded" else "failed"
    row.resolved_at = datetime.now(timezone.utc)
    row.revision += 1
    await record_event(
        session,
        "forge_operation",
        row.id,
        "forge_operation.result",
        {"state": row.state, "outcome": outcome.get("outcome"), "reason": outcome.get("reason")},
    )
    await session.commit()
    await session.refresh(row)
    return row


# --------------------------------------------------------------------------
# Forge binding -- issue #79/#80, WK-20260902-forge-binding (PR B4)
#
# The write side of `gateway/app/services/forge_routing.py`'s
# `project_forge_binding`. Kept in `store.py` rather than in
# `forge_routing.py` itself, the same separation this file already keeps for
# every other domain: `forge_routing.project_forge_binding` is the single
# READ that decides routing, and every WRITE to the entity it reads goes
# through this module, like `create_task`/`decide_task_approval` do for
# `TaskModel`.
# --------------------------------------------------------------------------


async def upsert_scm_association(
    session: AsyncSession,
    *,
    project_id: str,
    repo_identity: str,
    confirm: bool = False,
    provider: str = "github",
) -> ScmAssociationModel:
    """Declares (or re-declares, or confirms) a project's forge binding.

    One row per `(project_id, provider)` (`scm_associations_project_provider_idx`,
    `migrations/0016_forge_binding.sql`) -- a second call for a project
    already bound UPDATES that row rather than creating a second one, so
    `forge_routing.project_forge_binding` never has to pick among several.

    `confidence` only ever reads `confirmed` when `confirm=True` is passed
    THIS call, by this operator, right now -- never inferred from a prior
    call, from `repo_identity` staying the same across calls, or from any
    other signal. Re-declaring a DIFFERENT `repo_identity` over an already
    `confirmed` row drops it back to `declared`: a confirmation is a claim
    about the repository named at confirmation time, and it does not carry
    over to a different one the operator did not confirm. See
    `ScmAssociationModel`'s own docstring for the fuller reasoning against
    ever promoting `confidence` automatically.
    """
    project = await session.get(ProjectModel, project_id)
    if project is None or not project.enabled:
        raise ValueError("unknown_project")
    if not REPO_IDENTITY_PATTERN.match(repo_identity):
        raise ValueError("invalid_repo_identity")

    result = await session.execute(
        select(ScmAssociationModel).where(
            ScmAssociationModel.project_id == project_id,
            ScmAssociationModel.provider == provider,
        )
    )
    row = result.scalar_one_or_none()
    now = datetime.now(timezone.utc)
    # `remote_url` is `scm_associations`'s pre-#79 not-null column
    # (`migrations/0009_control_plane.sql`), from when this table's only
    # planned writer was a future automatic discovery scan that would have
    # observed a real URL first and derived `repo_identity` from it. This
    # PR's writer runs the other direction -- an operator names
    # `repo_identity` directly -- so the canonical GitHub HTTPS form is
    # derived here to satisfy the column, not read from anywhere.
    canonical_remote_url = f"https://github.com/{repo_identity}.git"
    confidence = "declared"
    if row is None:
        row = ScmAssociationModel(
            id=str(uuid4()),
            project_id=project_id,
            provider=provider,
            remote_url=canonical_remote_url,
            repo_identity=repo_identity,
            confidence="confirmed" if confirm else confidence,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
    else:
        if confirm:
            confidence = "confirmed"
        elif row.repo_identity == repo_identity:
            # Re-declaring the SAME repo_identity without confirming does not
            # downgrade an already-confirmed row -- only a *different*
            # repo_identity does (this function's own docstring). Repeating
            # the identical call an operator already confirmed is not new
            # information.
            confidence = row.confidence
        row.remote_url = canonical_remote_url
        row.repo_identity = repo_identity
        row.confidence = confidence
        row.updated_at = now
    await record_event(
        session,
        "scm_association",
        row.id if row.id else project_id,
        "scm_association.declared",
        {"project_id": project_id, "provider": provider, "repo_identity": repo_identity, "confidence": row.confidence},
    )
    await session.commit()
    await session.refresh(row)
    return row


async def recover_tasks_after_startup(session: AsyncSession) -> dict[str, int]:
    now = datetime.now(timezone.utc)
    recovered = {"expired": 0, "lost": 0}
    result = await session.execute(select(TaskModel))
    for task in result.scalars():
        if task.state in {TaskState.COMPLETED.value, TaskState.FAILED.value, TaskState.CANCELLED.value, TaskState.EXPIRED.value}:
            continue
        if _as_utc(task.expires_at) <= now:
            task.state = TaskState.EXPIRED.value
            task.completed_at = now
            task.revision += 1
            await record_event(session, "task", task.id, "task.recovered", {"state": task.state})
            if task.mission_id:
                mission = await session.get(MissionModel, task.mission_id)
                if mission is not None and mission.active_task_id == task.id:
                    await transition_mission_state(
                        session,
                        mission,
                        mission_state_from_task_state(task.state),
                        task_id=task.id,
                        event_type="mission.recovered",
                        payload={"task_state": task.state},
                    )
            recovered["expired"] += 1
        elif task.state in {
            TaskState.RUNNING.value,
            TaskState.PAUSING.value,
            TaskState.PAUSED.value,
            TaskState.RESUMING.value,
            TaskState.RESTARTING.value,
        }:
            task.state = TaskState.LOST.value
            task.completed_at = now
            task.revision += 1
            await record_event(session, "task", task.id, "task.recovered", {"state": task.state})
            if task.mission_id:
                mission = await session.get(MissionModel, task.mission_id)
                if mission is not None and mission.active_task_id == task.id:
                    await transition_mission_state(
                        session,
                        mission,
                        mission_state_from_task_state(task.state),
                        task_id=task.id,
                        event_type="mission.recovered",
                        payload={"task_state": task.state},
                    )
            recovered["lost"] += 1
    await session.commit()
    return recovered


async def get_logs(session: AsyncSession, task_id: str, offset: int = 0, limit: int = 500) -> list[TaskLogModel]:
    result = await session.execute(
        select(TaskLogModel)
        .where(TaskLogModel.task_id == task_id)
        .where(TaskLogModel.offset >= offset)
        .order_by(TaskLogModel.offset.asc())
        .limit(limit)
    )
    return list(result.scalars())


async def worker_correlation_for_task(session: AsyncSession, task_id: str):
    return (await session.execute(select(WorkerMissionCorrelationModel).where(
        WorkerMissionCorrelationModel.task_id == task_id
    ))).scalar_one_or_none()


async def store_result(session: AsyncSession, task_id: str, result: dict, final_state: TaskState) -> TaskModel:
    task = await session.get(TaskModel, task_id)
    if task is None:
        raise ValueError("unknown_task")
    correlation = await worker_correlation_for_task(session, task_id)
    if correlation is not None:
        expected = {"request_id": correlation.request_id, "commit": correlation.source_commit,
                    "repository": correlation.repository}
        if final_state == TaskState.COMPLETED and result.get("worker_source") != expected:
            final_state = TaskState.FAILED
            result = {"final_state": "failed", "error": "worker_source_verification_failed"}
    if (final_state == TaskState.COMPLETED and task.delivery_json
            and task.mode in (TaskMode.EDIT.value, TaskMode.IMPLEMENT.value)):
        requested = DeliveryRequest.model_validate_json(task.delivery_json)
        proof = result.get("execution_lifecycle")
        outcome = result.get("delivery")
        if (not isinstance(proof, dict) or proof.get("workspace_verified") is not True
                or proof.get("branch") != requested.branch
                or proof.get("base_branch") != requested.base_branch
                or not isinstance(proof.get("base_commit"), str)
                or not re.fullmatch(r"[0-9a-f]{40,64}", proof["base_commit"])
                or proof.get("changes_observed") is not True
                or result.get("return_code") != 0
                or result.get("no_changes") is not False
                or not isinstance(outcome, dict)
                or outcome.get("branch") != requested.branch
                or outcome.get("pushed") is not requested.allow_push
                or (requested.allow_push and outcome.get("outcome") != "committed_and_pushed")
                or (not requested.allow_push and outcome.get("outcome") not in ("committed_only", "skipped"))
                or (outcome.get("outcome") == "skipped"
                    and outcome.get("reason") != "executor_delivery_disabled")
                or (outcome.get("outcome") != "skipped"
                    and (not isinstance(proof.get("result_commit"), str)
                         or not re.fullmatch(r"[0-9a-f]{40,64}", proof["result_commit"])
                         or proof["result_commit"] != outcome.get("commit")
                         or proof["result_commit"] == proof["base_commit"]))
                or (requested.allow_push and outcome.get("remote_sha") != proof.get("result_commit"))):
            final_state = TaskState.FAILED
            result = {**result, "final_state": "failed", "error": "execution_lifecycle_unverified"}
    task.result_json = json.dumps(result, ensure_ascii=True)
    # Preserve a categorical reason even for pre-runner refusals that emitted
    # neither subprocess logs nor a return_code. Never persist raw error text
    # in last_error, which is exposed through MCP status.
    if final_state == TaskState.FAILED:
        task.last_error = task_failure_code(result.get("error"))
    task.command_json = json.dumps(result.get("command", []), ensure_ascii=True)
    # `provider_run_ref` is the engine-neutral name (WK-20260830); the `or`
    # keeps a not-yet-upgraded codex agent -- which still only ever sends
    # `codex_session_id` -- working unchanged. `tasks.session_id` itself is
    # NOT renamed here: it is published API surface consumed by
    # `continue_codex_session` and the mobile client, and that rename belongs
    # to issue #41b, not to this slice.
    task.session_id = result.get("provider_run_ref") or result.get("codex_session_id")
    if "delivery" in result:
        task.delivery_result_json = json.dumps(result["delivery"], ensure_ascii=True)
    task.state = final_state.value
    task.completed_at = datetime.now(timezone.utc)
    task.revision += 1
    await record_event(session, "task", task.id, "task.result", {"state": task.state})
    if task.mission_id:
        mission = await session.get(MissionModel, task.mission_id)
        if mission is not None and mission.active_task_id == task.id:
            attempt = (
                await session.execute(
                    select(MissionAttemptModel).where(MissionAttemptModel.task_id == task.id)
                )
            ).scalar_one_or_none()
            if attempt is not None:
                attempt.completed_at = task.completed_at
                attempt.outcome = task.state
            mission_target = mission_state_from_task_state(task.state)
            completion_payload: dict = {"task_state": task.state}
            if task.state == TaskState.COMPLETED.value and mission.requested_mode == TaskMode.IMPLEMENT.value:
                project = await session.get(ProjectModel, mission.project_id)
                policy = completion_policy_from_project_config(
                    project.config_json if project is not None else None,
                    mission.delivery_json,
                )
                evidence = build_completion_evidence(
                    task_state=task.state,
                    result_json=task.result_json,
                    delivery_result_json=task.delivery_result_json,
                    delivery_mode=policy.delivery_mode.value,
                )
                decision = evaluate_completion_gate(evidence, policy)
                completion_payload["completion_evidence"] = evidence.to_dict()
                completion_payload["completion_gate"] = decision.to_dict()
                if not decision.complete:
                    # The execution attempt finished, but the Mission did not.
                    # REVIEWING is deliberately non-terminal and keeps the
                    # missing validation/delivery evidence visible to operators.
                    mission_target = MissionState.REVIEWING.value
                    mission.last_error = "Completion gate: " + ", ".join(decision.reasons)
                else:
                    mission.last_error = None
            await transition_mission_state(
                session,
                mission,
                mission_target,
                task_id=task.id,
                event_type="mission.attempt_completed",
                payload=completion_payload,
            )
    await session.commit()
    await session.refresh(task)
    return task


async def restart_finished_task(
    session: AsyncSession,
    task_id: str,
    *,
    executor_online: bool,
) -> TaskModel:
    task = await session.get(TaskModel, task_id)
    if await worker_correlation_for_task(session, task_id) is not None:
        raise ValueError("worker_task_restart_not_supported")
    if task is None:
        raise ValueError("unknown_task")
    if task.state not in {
        TaskState.COMPLETED.value,
        TaskState.FAILED.value,
        TaskState.CANCELLED.value,
        TaskState.EXPIRED.value,
        TaskState.LOST.value,
    }:
        raise ValueError("task_not_finished")

    await session.execute(delete(TaskLogModel).where(TaskLogModel.task_id == task.id))
    task.state = (
        TaskState.QUEUED.value if executor_online else TaskState.WAITING_EXECUTOR.value
    )
    task.started_at = None
    task.completed_at = None
    task.last_error = None
    task.result_json = None
    task.command_json = None
    # WK-20260830-chatgpt-entry-provider-and-delivery: without this, a
    # restarted task keeps the *previous* run's delivery outcome
    # (branch/commit/pushed) and reports it as if it belonged to the new
    # attempt. `delivery_json` (what was requested) is left alone -- a
    # restart does not change what the operator authorized.
    task.delivery_result_json = None
    task.revision += 1
    await record_event(
        session,
        "task",
        task.id,
        "task.restarted",
        {
            "state": task.state,
            "executor_online": executor_online,
            "continued_session_id": task.session_id,
        },
    )
    if task.mission_id:
        mission = await session.get(MissionModel, task.mission_id)
        if mission is not None and mission.active_task_id == task.id:
            await transition_mission_state(
                session,
                mission,
                mission_state_from_task_state(task.state),
                task_id=task.id,
                event_type="mission.replanned",
                payload={"attempt_reason": "restart", "task_state": task.state},
            )
    await session.commit()
    await session.refresh(task)
    return task


async def create_oauth_authorization_code(
    session: AsyncSession,
    *,
    code: str,
    client_id: str,
    redirect_uri: str,
    user_id: str,
    scopes: list[str],
    code_challenge: str,
    code_challenge_method: str,
    expires_at: datetime,
) -> None:
    session.add(
        OAuthAuthorizationCodeModel(
            code_hash=hash_token(code),
            client_id=client_id,
            redirect_uri=redirect_uri,
            user_id=user_id,
            scopes_json=json.dumps(scopes, ensure_ascii=True),
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            expires_at=expires_at,
            created_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()


async def consume_oauth_authorization_code(session: AsyncSession, code: str) -> OAuthAuthorizationCodeModel | None:
    item = await session.get(OAuthAuthorizationCodeModel, hash_token(code))
    if item is None:
        return None
    if item.consumed_at is not None:
        return None
    if _as_utc(item.expires_at) <= datetime.now(timezone.utc):
        return None
    item.consumed_at = datetime.now(timezone.utc)
    await session.commit()
    await session.refresh(item)
    return item


async def create_oauth_access_token(
    session: AsyncSession,
    *,
    token: str,
    client_id: str,
    user_id: str,
    scopes: list[str],
    expires_at: datetime,
    grant_id: str | None = None,
) -> None:
    session.add(
        OAuthAccessTokenModel(
            token_hash=hash_token(token),
            client_id=client_id,
            user_id=user_id,
            scopes_json=json.dumps(scopes, ensure_ascii=True),
            expires_at=expires_at,
            created_at=datetime.now(timezone.utc),
            grant_id=grant_id,
        )
    )
    await session.commit()


async def get_oauth_access_token(session: AsyncSession, token: str) -> OAuthAccessTokenModel | None:
    """The token row, or None when the token may not be used.

    Expiry and revocation are both refused **here**, inside the lookup every
    caller already makes, rather than at the call sites. There are two of them —
    the MCP transport and the mobile API — and a revocation honoured by one and
    not the other is a revocation that did not happen.
    """
    item = await session.get(OAuthAccessTokenModel, hash_token(token))
    if item is None:
        return None
    if item.revoked_at is not None:
        return None
    if _as_utc(item.expires_at) <= datetime.now(timezone.utc):
        return None
    return item


async def create_control_session(
    session: AsyncSession, *, token: str, user_id: str, created_at: datetime,
    expires_at: datetime,
) -> None:
    """Persist only the hash of a Control cookie token."""
    session.add(ControlSessionModel(
        token_hash=hash_token(token), user_id=user_id, created_at=created_at,
        last_seen_at=created_at, expires_at=expires_at,
    ))
    await session.commit()


async def get_control_session(
    session: AsyncSession, token: str, *, now: datetime, idle_deadline: datetime,
) -> ControlSessionModel | None:
    """Resolve a live Control session without touching PBKDF2."""
    item = await session.get(ControlSessionModel, hash_token(token))
    if item is None or item.revoked_at is not None:
        return None
    if _as_utc(item.expires_at) <= now or _as_utc(item.last_seen_at) <= idle_deadline:
        return None
    item.last_seen_at = now
    await session.commit()
    return item


async def revoke_control_session(session: AsyncSession, token: str, *, now: datetime) -> bool:
    item = await session.get(ControlSessionModel, hash_token(token))
    if item is None or item.revoked_at is not None:
        return False
    item.revoked_at = now
    await session.commit()
    return True


# Why a refresh token was refused. Only `reused` reaches the caller as anything
# other than a flat 401: the client is told nothing, but the *server* has to
# tell replay apart from theft, because theft revokes the grant.
REFRESH_UNKNOWN = "unknown"
REFRESH_REVOKED = "revoked"
REFRESH_REUSED = "reused"
REFRESH_EXPIRED = "expired"
REFRESH_VALID = "valid"


async def inspect_refresh_token(
    session: AsyncSession, token: str
) -> tuple[str, OAuthRefreshTokenModel | None]:
    """Classify a presented refresh token without deciding what to do about it.

    The verdict lives here, next to the timestamps it is computed from, so the
    route does not re-implement expiry comparison against a column that may come
    back naive from SQLite and aware from Postgres.
    """
    item = await session.get(OAuthRefreshTokenModel, hash_token(token))
    if item is None:
        return REFRESH_UNKNOWN, None
    if item.revoked_at is not None:
        return REFRESH_REVOKED, item
    if item.consumed_at is not None:
        # Single use. A second presentation is a replay or a stolen copy, and
        # the two are indistinguishable from here — so it is treated as theft.
        return REFRESH_REUSED, item
    if _as_utc(item.expires_at) <= datetime.now(timezone.utc):
        return REFRESH_EXPIRED, item
    return REFRESH_VALID, item


async def issue_auth_grant(
    session: AsyncSession,
    *,
    grant_id: str,
    access_token: str,
    refresh_token: str,
    client_id: str,
    user_id: str,
    scopes: list[str],
    access_expires_at: datetime,
    refresh_expires_at: datetime,
    event_type: str,
    rotated_from_hash: str | None = None,
) -> bool:
    """Write one sign-in (or one rotation) and its audit record, in one commit.

    Returns False when a rotation lost a race — see below — having written
    nothing. A sign-in always returns True.

    Rotation consumes the previous refresh token in the same transaction that
    issues the replacement: committing them separately leaves a window in which
    both are usable, which is exactly the state `inspect_refresh_token` treats
    as theft.

    The consumption is a conditional UPDATE and its row count is checked, rather
    than a read-then-write. Two refreshes arriving together both read an
    unconsumed token and both would mint a pair, so single use would hold only
    when nobody tested it. Whoever the database lets consume the row proceeds;
    the loser is told nothing was written and answers like any other rejected
    credential.

    **Nothing this function writes carries a personal identifier** — not the
    audit payload, and not the two token rows either. The actor is `user_id`
    everywhere: in `entity_id` on the audit row and in the `user_id` column on
    both tokens. `security-standards.md` §2 names e-mail explicitly and adds
    that PII is never stored plaintext in a synced directory, and the default
    `database_url` is a SQLite file inside this checkout, which sits under
    `~/Sync`.

    The scope of that sentence is the point of it. An earlier cut made the same
    §2 argument in this docstring while writing `user_email` into
    `oauth_access_tokens` and `oauth_refresh_tokens` twenty and thirty lines
    below, and the test behind it asserted on `audit_events` alone — so the
    reasoning retired the risk for the next reader while the field was still
    there. `migrations/0004_drop_user_email.sql` removes the columns; the
    registry lookup that used to fall back to the stored e-mail now resolves by
    `user_id`, which is the same registry key and was always tried first.

    A token row is a credential record: it needs to say *which account* the
    credential belongs to, and the opaque id says that. Whose e-mail address
    that is belongs in `users.json` and nowhere else.
    """
    now = datetime.now(timezone.utc)
    if rotated_from_hash is not None:
        consumed = await session.execute(
            update(OAuthRefreshTokenModel)
            .where(OAuthRefreshTokenModel.token_hash == rotated_from_hash)
            .where(OAuthRefreshTokenModel.consumed_at.is_(None))
            .where(OAuthRefreshTokenModel.revoked_at.is_(None))
            .values(consumed_at=now)
        )
        if consumed.rowcount != 1:
            await session.rollback()
            return False
    session.add(
        OAuthAccessTokenModel(
            token_hash=hash_token(access_token),
            client_id=client_id,
            user_id=user_id,
            scopes_json=json.dumps(scopes, ensure_ascii=True),
            expires_at=access_expires_at,
            created_at=now,
            grant_id=grant_id,
        )
    )
    session.add(
        OAuthRefreshTokenModel(
            token_hash=hash_token(refresh_token),
            grant_id=grant_id,
            client_id=client_id,
            user_id=user_id,
            scopes_json=json.dumps(scopes, ensure_ascii=True),
            expires_at=refresh_expires_at,
            created_at=now,
        )
    )
    await record_event(
        session,
        AUTH_ENTITY_TYPE,
        user_id,
        event_type,
        {
            "grant_id": grant_id,
            "client_id": client_id,
            "scopes": scopes,
            "rotated": rotated_from_hash is not None,
        },
    )
    await session.commit()
    return True


async def revoke_auth_grant(
    session: AsyncSession, *, grant_id: str, user_id: str, reason: str
) -> dict[str, int]:
    """Revoke every credential issued under one grant.

    Both tables, one commit: leaving the access tokens behind would mean a
    sign-out that keeps working for the rest of the access-token TTL, which is
    the failure the endpoint exists to prevent.

    **Three tables, since issue #11.** An artifact download token is a third
    credential this actor holds, and the first version of #11 left it alive
    through a sign-out: the session died and the minted token kept streaming an
    APK for the rest of its TTL — the exact failure this docstring's second
    paragraph says the endpoint exists to prevent, and a contradiction of
    `docs/security.md`'s "revogação vale para os dois transportes". A council
    round reproduced it (`200`, full body, after a `200` from `/auth/revoke`).

    Revoked **by grant**, which the first cut of this fix got wrong and a second
    council round caught. Deleting by actor alone made a *dead* refresh token
    dangerous: `POST /api/v1/auth/revoke` deliberately acts on a token it has
    already classified as consumed or revoked (see `routes/auth.py`), the two
    `UPDATE`s above are no-ops in that case, and the by-actor `DELETE` was the
    one statement that still hit something — so an unauthenticated replay of a
    long-dead token killed the download tokens of a *live* grant, repeatably.
    The same widening let a ChatGPT sign-out abort an APK transfer on the
    operator's phone.

    So `artifact_download_tokens.grant_id` records which grant minted the token,
    and revocation stays inside it. A grantless access token (the browser OAuth
    flow issues those) revokes the grantless download tokens of that actor and
    nothing else, which is the same rule read through a null.
    """
    now = datetime.now(timezone.utc)
    access = await session.execute(
        update(OAuthAccessTokenModel)
        .where(OAuthAccessTokenModel.grant_id == grant_id)
        .where(OAuthAccessTokenModel.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    refresh = await session.execute(
        update(OAuthRefreshTokenModel)
        .where(OAuthRefreshTokenModel.grant_id == grant_id)
        .where(OAuthRefreshTokenModel.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    downloads = await _revoke_artifact_download_tokens(session, user_id, grant_id=grant_id)
    revoked = {"access_tokens": max(access.rowcount, 0), "refresh_tokens": max(refresh.rowcount, 0)}
    # Only record when something was actually revoked. `/revoke` is idempotent
    # and its own contract blesses the retry, so a client (or an unauthenticated
    # caller with one recovered token) can drive this repeatedly; writing an
    # `auth.credentials_revoked` row on every no-op call floods the audit trail
    # with `0/0` rows that bury the real revocations — the more so now that the
    # retention sweep no longer ages `auth.credentials_revoked` out.
    #
    # `downloads` counts in that test: revoking only a grant's artifact download
    # tokens is still a real revocation, and the row is the only record of it.
    if revoked["access_tokens"] or revoked["refresh_tokens"] or downloads:
        await record_event(
            session,
            AUTH_ENTITY_TYPE,
            user_id,
            "auth.credentials_revoked",
            {
                "grant_id": grant_id,
                "reason": reason,
                "artifact_download_tokens": downloads,
                **revoked,
            },
        )
    await session.commit()
    return revoked


async def revoke_access_token(
    session: AsyncSession, *, token: str, user_id: str, reason: str
) -> dict[str, int]:
    """Revoke one access token that belongs to no grant.

    The browser OAuth flow issues those: there is no refresh chain to revoke,
    so revocation stops at the token presented — and, since issue #11, at the
    download tokens minted *under that same grantless credential*, for the
    reason `revoke_auth_grant` gives above. Both revocation doors have to close
    the same set of credentials, or which door the caller used decides what
    stays alive (`design-standards.md` §3).

    `grant_id=None` here is a value, not an omission: it addresses exactly the
    download tokens minted by a grantless session. Signing out of ChatGPT must
    not abort a download the phone started under its own grant.
    """
    item = await session.get(OAuthAccessTokenModel, hash_token(token))
    revoked = {"access_tokens": 0, "refresh_tokens": 0}
    if item is not None and item.revoked_at is None:
        item.revoked_at = datetime.now(timezone.utc)
        revoked["access_tokens"] = 1
    downloads = await _revoke_artifact_download_tokens(session, user_id, grant_id=None)
    # Only record a real revocation — see `revoke_auth_grant`. A retry against an
    # already-revoked or unknown access token revokes nothing and must not add a
    # `0/0` audit row.
    if revoked["access_tokens"] or revoked["refresh_tokens"] or downloads:
        await record_event(
            session,
            AUTH_ENTITY_TYPE,
            user_id,
            "auth.credentials_revoked",
            {
                "grant_id": None,
                "reason": reason,
                "artifact_download_tokens": downloads,
                **revoked,
            },
        )
    await session.commit()
    return revoked


async def _revoke_artifact_download_tokens(
    session: AsyncSession, user_id: str, *, grant_id: str | None
) -> int:
    """Drop the download tokens one grant minted for one actor. Returns how many.

    Both keys, always. `user_id` alone was the first cut and it reached across
    grants (see `revoke_auth_grant`); `grant_id` alone would let a stolen grant
    id address another account's rows. `grant_id=None` is a real value that
    addresses the grantless browser-OAuth session's own tokens.

    Deleted rather than flagged `revoked_at`: the row's whole purpose is to
    authorize, it is already swept on expiry, and a deleted row cannot be
    resurrected by a bug that forgets to read a flag — the fail-closed
    direction (`design-standards.md` §6).

    Defined here, next to both revocation paths, rather than in the artifacts
    section below: it is part of what revocation *means* in this store, and a
    guard the next revocation path has to remember is a guard it will forget
    (`design-standards.md` §3).
    """
    result = await session.execute(
        delete(ArtifactDownloadTokenModel)
        .where(ArtifactDownloadTokenModel.user_id == user_id)
        .where(
            ArtifactDownloadTokenModel.grant_id.is_(None)
            if grant_id is None
            else ArtifactDownloadTokenModel.grant_id == grant_id
        )
    )
    return max(result.rowcount, 0)


async def record_auth_event(
    session: AsyncSession, *, user_id: str, event_type: str, payload: dict
) -> None:
    """Persist one authentication event on its own.

    Failed sign-ins are recorded here. The payload carries a reason and never
    the credential, nor the string the caller typed as a username: an audit
    table that stores unvalidated input is a log-forging surface and, when the
    caller typed a password into the wrong field, a credential store.
    """
    await record_event(session, AUTH_ENTITY_TYPE, user_id, event_type, payload)
    await session.commit()


async def purge_expired_audit_events(
    session: AsyncSession, *, retention_days: int, now: datetime | None = None
) -> int:
    """Drop **authentication** audit rows older than the window. Returns how many.

    `POST /api/v1/auth/sign-in` is the first unauthenticated write path into
    this table: a wrong password commits a row, and the rate limiter bounds the
    write *rate*, not the total. Before this, nothing removed an audit row at
    all — the startup sweep collected `idempotency_records` only — so a caller
    that never authenticated could grow the operator's database indefinitely.

    Scoped to `AUTH_SWEEPABLE_EVENT_TYPES`, and that scope is the point. The
    window bounds high-volume rows — a rejected sign-in an unauthenticated caller
    drives, and the `auth.token_refreshed`/`auth.signed_in` rows a client on a
    schedule produces — so it ages out *only* those. An earlier cut scoped it to
    `entity_type == "auth"`, which also deleted `auth.credentials_revoked`
    — including `{reason:"refresh_token_reuse"}`, the single durable record that a
    stolen refresh token was replayed on a grant, and `{reason:"account_unavailable"}`,
    a forced revocation. A knob documented as a *spam* control must not age out
    breach evidence, exactly as it must not age out `task.approved` (which the
    `entity_type` filter already spared). The successful `/revoke` no-op rows that
    used to share this scope no longer exist — `revoke_auth_grant` stopped writing
    them (see above).

    Everything outside that set — the task, issue, epic, conversation and
    artifact rows — is reachable only by an authenticated actor and is kept.

    A non-positive window means "keep everything", for a deployment that exports
    the table elsewhere. It is an explicit opt-in to unbounded growth.

    Deletes by timestamp in one statement rather than loading the rows: the
    whole point is the case where there are a great many of them.
    """
    if retention_days <= 0:
        return 0
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=retention_days)
    result = await session.execute(
        delete(AuditEventModel)
        .where(AuditEventModel.entity_type == AUTH_ENTITY_TYPE)
        .where(AuditEventModel.event_type.in_(AUTH_SWEEPABLE_EVENT_TYPES))
        .where(AuditEventModel.created_at < cutoff),
        # The delete happens in the database, not by evaluating the predicate
        # against whatever this session happens to have loaded. Letting
        # SQLAlchemy synchronize means comparing an aware cutoff against rows
        # SQLite hands back naive, and the sweep of a large table is exactly the
        # case where loading them is what must not happen.
        execution_options={"synchronize_session": False},
    )
    await session.commit()
    return max(result.rowcount, 0)


async def store_message_receipt(session: AsyncSession, message_id: str, executor_id: str, message_type: str) -> bool:
    current = await session.get(MessageReceiptModel, message_id)
    if current is not None:
        return False
    session.add(
        MessageReceiptModel(
            message_id=message_id,
            executor_id=executor_id,
            message_type=message_type,
            created_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()
    return True

async def list_tasks_page(
    session: AsyncSession,
    *,
    project_ids: list[str] | None,
    states: list[str] | None = None,
    after: tuple[str, str] | None = None,
    limit: int = 50,
) -> list[TaskModel]:
    """Tasks the caller may see, newest first, over-fetched by one.

    `project_ids` of None means unrestricted (admin); an empty list means the
    caller sees nothing, which is a different thing and must not be collapsed
    into the former. The visibility filter is applied to the QUERY: filtering
    after loading is how a page count ends up describing rows the caller may not
    see.

    Returns `limit + 1` rows when more exist, which is what lets the caller
    report `hasMore` authoritatively without a second COUNT — the contract
    forbids inferring the end of a list from a short page, precisely because
    authorization can shorten one.

    Ordering is `(created_at DESC, id DESC)` and the cursor carries both. Time
    alone is not unique: two tasks created in the same instant would make a
    cursor skip one or repeat it forever.
    """
    statement = select(TaskModel)
    if project_ids is not None:
        if not project_ids:
            return []
        statement = statement.where(TaskModel.project_id.in_(project_ids))
    if states:
        statement = statement.where(TaskModel.state.in_(states))
    if after is not None:
        created_at, task_id = after
        # A real datetime, never a string. SQLAlchemy demotes a string bind to
        # a text comparison against the DateTime column: on SQLite that happens
        # to sort correctly *except* when `str(datetime)` omits the fractional
        # part on a whole second, which silently truncated the list; on Postgres
        # a text bind against timestamptz is wrong far more often than not.
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        statement = statement.where(
            or_(
                TaskModel.created_at < created_at,
                and_(TaskModel.created_at == created_at, TaskModel.id < task_id),
            )
        )
    statement = statement.order_by(TaskModel.created_at.desc(), TaskModel.id.desc()).limit(limit + 1)
    result = await session.execute(statement)
    return list(result.scalars())


async def get_task_for_projects(
    session: AsyncSession, task_id: str, project_ids: list[str] | None
) -> TaskModel | None:
    """A task the caller may see, or None.

    None covers "does not exist" and "not yours" alike. The caller turns both
    into `not_found`, because distinguishing them confirms an identifier exists
    to someone who was not given it.
    """
    task = await session.get(TaskModel, task_id)
    if task is None:
        return None
    if project_ids is not None and task.project_id not in project_ids:
        return None
    return task


async def get_mission_for_projects(
    session: AsyncSession, mission_id: str, project_ids: list[str] | None
) -> MissionModel | None:
    mission = await session.get(MissionModel, mission_id)
    if mission is None:
        return None
    if project_ids is not None and mission.project_id not in project_ids:
        return None
    return mission


async def get_mission_active_task(session: AsyncSession, mission: MissionModel) -> TaskModel | None:
    if mission.active_task_id is None:
        return None
    return await session.get(TaskModel, mission.active_task_id)


async def get_mission_issue_snapshot(
    session: AsyncSession, mission_id: str
) -> MissionIssueSnapshotModel | None:
    result = await session.execute(
        select(MissionIssueSnapshotModel).where(MissionIssueSnapshotModel.mission_id == mission_id)
    )
    return result.scalar_one_or_none()


async def find_active_issue_mission_snapshots(
    session: AsyncSession,
    *,
    project_id: str,
    issue_id: str,
    provider: str,
) -> list[tuple[MissionIssueSnapshotModel, MissionModel]]:
    result = await session.execute(
        select(MissionIssueSnapshotModel, MissionModel)
        .join(MissionModel, MissionModel.id == MissionIssueSnapshotModel.mission_id)
        .where(MissionIssueSnapshotModel.project_id == project_id)
        .where(MissionIssueSnapshotModel.issue_id == issue_id)
        .where(MissionIssueSnapshotModel.provider == provider)
        .where(~MissionModel.state.in_(TERMINAL_MISSION_STATES))
        .order_by(MissionModel.created_at.desc(), MissionModel.id.desc())
    )
    return list(result.all())


async def list_mission_attempts(session: AsyncSession, mission_id: str) -> list[MissionAttemptModel]:
    result = await session.execute(
        select(MissionAttemptModel)
        .where(MissionAttemptModel.mission_id == mission_id)
        .order_by(MissionAttemptModel.attempt_number.asc())
    )
    return list(result.scalars())


async def list_mission_events_page(
    session: AsyncSession,
    mission_id: str,
    *,
    after: tuple[str, str] | None = None,
    limit: int = 50,
    include_attempt_events: bool = False,
) -> list[MissionEventModel]:
    statement = select(MissionEventModel).where(MissionEventModel.mission_id == mission_id)
    if not include_attempt_events:
        statement = statement.where(MissionEventModel.event_type != "mission.attempt_created")
    if after is not None:
        created_at, event_id = after
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        statement = statement.where(
            or_(
                MissionEventModel.created_at > created_at,
                and_(MissionEventModel.created_at == created_at, MissionEventModel.id > event_id),
            )
        )
    statement = statement.order_by(MissionEventModel.created_at.asc(), MissionEventModel.id.asc()).limit(limit + 1)
    result = await session.execute(statement)
    return list(result.scalars())


async def mission_has_attempt_completion(session: AsyncSession, mission_id: str) -> bool:
    result = await session.execute(
        select(MissionEventModel.id)
        .where(MissionEventModel.mission_id == mission_id)
        .where(MissionEventModel.event_type == "mission.attempt_completed")
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def get_recent_logs(
    session: AsyncSession, task_id: str, *, stream: str | None = None, limit: int = 20
) -> list[TaskLogModel]:
    """The most recent log lines, oldest-first within the slice.

    `get_logs` reads forward from an offset, which is right for a client
    resuming a stream and wrong for "what happened just before it failed":
    reading the first N and slicing the end of that window returns the oldest
    lines on any long session.
    """
    statement = select(TaskLogModel).where(TaskLogModel.task_id == task_id)
    if stream:
        statement = statement.where(TaskLogModel.stream == stream)
    statement = statement.order_by(TaskLogModel.offset.desc()).limit(limit)
    result = await session.execute(statement)
    return list(reversed(list(result.scalars())))


async def list_running_file_tasks_for_replay(
    session: AsyncSession, executor_id: str
) -> list[TaskModel]:
    """Outstanding deterministic TEST tasks, replayed on reconnect.

    Never requeue LLM tasks or revive terminal/cancelled tasks. The Agent's
    durable requestId receipt determines whether a file instruction already
    ran; replaying the envelope must never execute a finished request twice.
    """
    result = await session.execute(
        select(TaskModel)
        .where(TaskModel.executor_id == executor_id)
        .where(TaskModel.engine == "file")
        .where(TaskModel.mode == "test")
        .where(TaskModel.state == TaskState.RUNNING.value)
        .order_by(TaskModel.created_at.asc())
        .limit(100)
    )
    return list(result.scalars())


async def list_tasks_requiring_cancel_replay(
    session: AsyncSession,
    executor_id: str,
    *,
    max_age_seconds: int = DEFAULT_CANCEL_REPLAY_MAX_AGE_SECONDS,
    now: datetime | None = None,
) -> list[TaskModel]:
    """Cancelled tasks whose executor has not yet acknowledged the cancellation.

    Bounded by `max_age_seconds` since `task.state_changed` to CANCELLED
    (`completed_at`): an executor that reconnects long after a cancellation
    was issued has almost certainly already finished or been redeployed, and
    replaying past that point is stale noise, not a correctness need (issue
    #17). A task with no `completed_at` yet cannot happen for a CANCELLED
    task (`update_task_state` sets it in the same write), so the comparison
    never has to handle a null.
    """
    acknowledged = (
        select(AuditEventModel.entity_id)
        .where(AuditEventModel.entity_type == "task")
        .where(AuditEventModel.event_type == "task.cancel_acknowledged")
    )
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=max_age_seconds)
    result = await session.execute(
        select(TaskModel)
        .where(TaskModel.executor_id == executor_id)
        .where(TaskModel.state == TaskState.CANCELLED.value)
        .where(TaskModel.result_json.is_(None))
        .where(TaskModel.completed_at >= cutoff)
        .where(~TaskModel.id.in_(acknowledged))
        .order_by(TaskModel.created_at.asc())
    )
    return list(result.scalars())


_CONTROL_REPLAY_STATES = (
    TaskState.PAUSING.value,
    TaskState.RESUMING.value,
    TaskState.RESTARTING.value,
)


async def list_tasks_requiring_control_replay(
    session: AsyncSession,
    executor_id: str,
    *,
    max_age_seconds: int = DEFAULT_CONTROL_REPLAY_MAX_AGE_SECONDS,
    now: datetime | None = None,
) -> list[TaskModel]:
    """Tasks stuck in a pending pause/resume/restart, waiting for a `task.ack`
    the executor never sent before it disconnected.

    Unlike cancellation, PAUSING/RESUMING/RESTARTING are exclusively
    transitional: the only way out of one is the TASK_ACK handler in
    `gateway/app/main.py`, on accept or on reject. So the state column itself
    is the up-to-date signal that nothing has resolved it yet, and this needs
    no `audit_events` join the way `list_tasks_requiring_cancel_replay` does
    to know a task is *unacknowledged* — CANCELLED is also reachable as a
    stable end state by other paths, these three are not.

    Bounded by `max_age_seconds` since the most recent `task.state_changed`
    event for the task, the same way cancel replay is bounded by
    `completed_at` — this sibling query used to have no bound at all, so a
    year-old pending control was replayed on every single reconnect forever
    (issue #17 council, "the sweep skeptic"). There is no dedicated
    "entered this state at" column, so the last `task.state_changed` row is
    the transition timestamp: `update_task_state` writes one on every state
    write, including the write that put the task into PAUSING/RESUMING/
    RESTARTING in the first place.
    """
    last_state_change = (
        select(func.max(AuditEventModel.created_at))
        .where(AuditEventModel.entity_type == "task")
        .where(AuditEventModel.entity_id == TaskModel.id)
        .where(AuditEventModel.event_type == "task.state_changed")
        .correlate(TaskModel)
        .scalar_subquery()
    )
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=max_age_seconds)
    result = await session.execute(
        select(TaskModel)
        .where(TaskModel.executor_id == executor_id)
        .where(TaskModel.state.in_(_CONTROL_REPLAY_STATES))
        .where(last_state_change >= cutoff)
        .order_by(TaskModel.created_at.asc())
    )
    return list(result.scalars())


# --------------------------------------------------------------------------
# Decisions -- issue #6, extended by #79/#80's WK-20260902-forge-binding
# (PR B4) to project TWO sources, `TaskModel` and `ForgeOperationModel`, onto
# one feed. The operator asked for exactly one inbox, not two
# (`docs/api/README.md`'s Decision Center section has the full reasoning);
# this section is the store-layer half of that -- `routes/decisions.py`
# builds the DTO, this module supplies the merged, paginated rows.
#
# Id collision, resolved explicitly: a `TaskModel.id` and a
# `ForgeOperationModel.id` are both bare `uuid4()` strings from disjoint
# tables, so a random collision is astronomically unlikely -- but this PR
# does not rely on that. Every id this module exposes THROUGH THE DECISIONS
# SURFACE for a forge operation carries an explicit `forge:` prefix
# (`forge_decision_public_id`/`is_forge_decision_id` below); a `uuid4()`
# string can never contain a `:`, so the two id spaces this endpoint serves
# are disjoint BY CONSTRUCTION, not by randomness. A TaskModel's own id is
# never prefixed or otherwise changed -- the DTO's `id` field for a task
# decision is byte-for-byte what it always was, so no existing mobile
# client's cached decision id breaks.
# --------------------------------------------------------------------------

FORGE_DECISION_ID_PREFIX = "forge:"

# Fixed, arbitrary tie-break ranks for the cross-source cursor (see
# `list_decisions_page`'s docstring). Task sorts before forge at an
# EXACTLY-equal `created_at` -- a case two real rows will practically never
# hit at microsecond resolution, but the pagination math has to have SOME
# deterministic answer for it, so this is that answer, chosen once here.
_TASK_DECISION_RANK = 0
_FORGE_DECISION_RANK = 1

# Every `ForgeOperationKind` that is ever born `awaiting_approval` -- i.e.
# every kind `shared.policy.forge_operation_policy_level` classifies
# `SENSITIVE`. A read (`ISSUE_LIST`/`ISSUE_VIEW`) never needed a human
# decision, so it must never appear on `/api/v1/decisions`, the same way a
# `TaskModel` whose `policy_level` was never set (a READ/CONTROLLED_WRITE
# task) does not appear either (`policy_level.isnot(None)` below). Derived
# from the real policy function, not hand-duplicated, so a future
# `ForgeOperationKind` member is correctly classified here automatically.
_FORGE_DECISION_KIND_VALUES = frozenset(
    kind.value for kind in ForgeOperationKind if forge_operation_policy_level(kind) == PolicyLevel.SENSITIVE
)

# `ForgeOperationModel.state` values that mean "a human approved this",
# whether or not it has dispatched/finished yet. Mirrors `TaskModel`'s own
# split: `approval_state` is set once, at decision time, and never
# overwritten by what happens to the task afterward -- the decision-facing
# `state` here reads "approved" for as long as the underlying operation's
# OWN lifecycle keeps moving, the same way a task decision reads "approved"
# forever once decided, regardless of whether the task later completes or
# fails.
_FORGE_DECISION_APPROVED_LIFECYCLE_STATES = frozenset({"approved", "dispatched", "completed", "failed"})


def forge_decision_public_id(operation_id: str) -> str:
    """The `id` a `ForgeOperationModel` row is exposed under on

    `/api/v1/decisions` -- never the bare `forge_operations.id`. See this
    section's own module-level comment for why the prefix is what makes the
    two id spaces this endpoint serves provably disjoint.
    """
    return f"{FORGE_DECISION_ID_PREFIX}{operation_id}"


def is_forge_decision_id(decision_id: str) -> bool:
    return decision_id.startswith(FORGE_DECISION_ID_PREFIX)


def _forge_operation_id_from_decision_id(decision_id: str) -> str:
    return decision_id[len(FORGE_DECISION_ID_PREFIX):]


def decision_state_of(row: "TaskModel | ForgeOperationModel") -> str:
    """The caller-facing decision state for either source -- `pending`, or

    the recorded outcome. Lives here, not in `routes/decisions.py`, because
    `list_decisions_page`'s own `decision_states` filter has to agree with
    it exactly: both read this same mapping, so a row this function would
    report as `"approved"` can never be excluded by a `decision_states=
    ["approved"]` filter that used a different rule.
    """
    if isinstance(row, ForgeOperationModel):
        if row.state == FORGE_OPERATION_DECIDABLE_STATE:
            return "pending"
        if row.state in _FORGE_DECISION_APPROVED_LIFECYCLE_STATES:
            return "approved"
        return row.state  # "rejected" / "revision_requested"
    if row.state == TaskState.AWAITING_APPROVAL.value:
        return "pending"
    return row.approval_state or "unknown"


def _forge_decision_state_clause(states: list[str]):
    clauses = []
    for state in states:
        if state == "pending":
            clauses.append(ForgeOperationModel.state == FORGE_OPERATION_DECIDABLE_STATE)
        elif state == "approved":
            clauses.append(ForgeOperationModel.state.in_(_FORGE_DECISION_APPROVED_LIFECYCLE_STATES))
        else:  # "rejected" / "revision_requested" -- same raw value, forge side
            clauses.append(ForgeOperationModel.state == state)
    return or_(*clauses)


def _decision_source_rank(row: "TaskModel | ForgeOperationModel") -> int:
    return _FORGE_DECISION_RANK if isinstance(row, ForgeOperationModel) else _TASK_DECISION_RANK


async def list_decisions_page(
    session: AsyncSession,
    *,
    project_ids: list[str] | None,
    decision_states: list[str] | None = None,
    urgencies: list[str] | None = None,
    risks: list[str] | None = None,
    deadline_before: datetime | None = None,
    deadline_after: datetime | None = None,
    after: tuple[str, str] | None = None,
    limit: int = 50,
) -> list["TaskModel | ForgeOperationModel"]:
    """Decisions the caller may see, newest first, over-fetched by one (issue

    #6, extended by #79/#80 to merge in `ForgeOperationModel`). A "decision"
    is a `TaskModel` that has ever required approval (`policy_level` set
    once, never cleared) OR a `ForgeOperationModel` write
    (`_FORGE_DECISION_KIND_VALUES`) -- a forge READ never appears here, the
    same way a READ-mode task never does.

    Each source is queried SEPARATELY and merged in Python, not through a
    SQL `UNION`: the two tables share no common column set a portable
    `UNION` could select over without inventing NULL placeholders for
    columns only one side has, and a raw string `UNION` would have to
    duplicate every filter twice anyway. Both queries fetch up to `limit + 1`
    rows each (not `limit + 1` combined) -- correct because a full page can,
    in the worst case, come entirely from one source, and cheap because
    `limit` is bounded by `pagination.MAX_LIMIT` regardless of how deep the
    caller has paginated.

    Cross-source cursor continuation is the one genuinely subtle part.
    `after` decodes to `(createdAt, id)` where `id` is the PUBLIC id
    (`forge_decision_public_id` for a forge row, the bare task id
    otherwise) of the LAST row on the previous page -- from either source.
    Continuing correctly means: rows from the OTHER source at that exact
    `createdAt` must not be skipped OR repeated, even though this table has
    no natural ordering across two different id columns. This module
    resolves it with a fixed, arbitrary tie-break rank
    (`_TASK_DECISION_RANK` < `_FORGE_DECISION_RANK`): at an exactly-equal
    `createdAt`, every task row is defined to sort before every forge row.
    That makes the boundary condition for each source's own query fully
    expressible in SQL: a query for a source ranked AFTER the cursor's own
    source includes every row at the cursor's exact timestamp (none of them
    have been shown yet); a query for a source ranked BEFORE it excludes
    them all (they were necessarily already shown, on this page or an
    earlier one); a query for the cursor's OWN source uses the ordinary
    `id`-based tiebreak, unchanged from before this PR. In practice two
    decisions from different sources sharing an exactly-equal, microsecond
    `created_at` is not a case real traffic will hit; this exists so the
    pagination contract holds even if it does, rather than silently
    skipping or repeating a row.
    """
    if project_ids is not None and not project_ids:
        return []

    cursor_created_at: datetime | None = None
    cursor_rank: int | None = None
    cursor_task_id: str | None = None
    cursor_forge_id: str | None = None
    if after is not None:
        cursor_created_at, cursor_public_id = after
        if isinstance(cursor_created_at, str):
            cursor_created_at = datetime.fromisoformat(cursor_created_at)
        if is_forge_decision_id(cursor_public_id):
            cursor_rank = _FORGE_DECISION_RANK
            cursor_forge_id = _forge_operation_id_from_decision_id(cursor_public_id)
        else:
            cursor_rank = _TASK_DECISION_RANK
            cursor_task_id = cursor_public_id

    # -- TaskModel side: identical to this function's pre-#79/#80 behavior --
    task_statement = select(TaskModel).where(TaskModel.policy_level.isnot(None))
    if project_ids is not None:
        task_statement = task_statement.where(TaskModel.project_id.in_(project_ids))
    if decision_states:
        clauses = [
            TaskModel.state == TaskState.AWAITING_APPROVAL.value
            if state == "pending"
            else TaskModel.approval_state == state
            for state in decision_states
        ]
        task_statement = task_statement.where(or_(*clauses))
    if urgencies:
        task_statement = task_statement.where(TaskModel.priority.in_(urgencies))
    if risks:
        task_statement = task_statement.where(TaskModel.policy_level.in_(risks))
    if deadline_before is not None:
        task_statement = task_statement.where(TaskModel.expires_at <= deadline_before)
    if deadline_after is not None:
        task_statement = task_statement.where(TaskModel.expires_at >= deadline_after)
    if cursor_created_at is not None:
        if cursor_rank == _TASK_DECISION_RANK:
            task_statement = task_statement.where(
                or_(
                    TaskModel.created_at < cursor_created_at,
                    and_(TaskModel.created_at == cursor_created_at, TaskModel.id < cursor_task_id),
                )
            )
        else:  # cursor came from forge, which ranks AFTER task -- task rows at the exact timestamp are already spent
            task_statement = task_statement.where(TaskModel.created_at < cursor_created_at)
    task_statement = task_statement.order_by(TaskModel.created_at.desc(), TaskModel.id.desc()).limit(limit + 1)

    # -- ForgeOperationModel side --
    # `urgencies`/deadline filters never match a forge row (neither concept
    # exists on `ForgeOperationModel`) -- rather than teach the query to
    # produce zero rows the slow way, skip it outright when either is
    # active. Same posture for `risks`: every forge decision is
    # unconditionally `sensitive` (`shared.policy.forge_operation_policy_level`),
    # so a `risks` filter that excludes `sensitive` also means "no forge
    # rows can match".
    skip_forge = bool(urgencies) or deadline_before is not None or deadline_after is not None or (
        risks is not None and PolicyLevel.SENSITIVE.value not in risks
    )
    forge_rows: list[ForgeOperationModel] = []
    if not skip_forge:
        forge_statement = select(ForgeOperationModel).where(
            ForgeOperationModel.kind.in_(_FORGE_DECISION_KIND_VALUES)
        )
        if project_ids is not None:
            forge_statement = forge_statement.where(ForgeOperationModel.project_id.in_(project_ids))
        if decision_states:
            forge_statement = forge_statement.where(_forge_decision_state_clause(decision_states))
        if cursor_created_at is not None:
            if cursor_rank == _FORGE_DECISION_RANK:
                forge_statement = forge_statement.where(
                    or_(
                        ForgeOperationModel.created_at < cursor_created_at,
                        and_(
                            ForgeOperationModel.created_at == cursor_created_at,
                            ForgeOperationModel.id < cursor_forge_id,
                        ),
                    )
                )
            else:  # cursor came from task, which ranks BEFORE forge -- every forge row at the exact timestamp is still pending
                forge_statement = forge_statement.where(ForgeOperationModel.created_at <= cursor_created_at)
        forge_statement = forge_statement.order_by(
            ForgeOperationModel.created_at.desc(), ForgeOperationModel.id.desc()
        ).limit(limit + 1)
        forge_result = await session.execute(forge_statement)
        forge_rows = list(forge_result.scalars())

    task_result = await session.execute(task_statement)
    task_rows = list(task_result.scalars())

    combined = sorted(
        [*task_rows, *forge_rows],
        key=lambda row: (row.created_at, -_decision_source_rank(row), row.id),
        reverse=True,
    )
    return combined[: limit + 1]


async def get_decision_for_projects(
    session: AsyncSession, decision_id: str, project_ids: list[str] | None
) -> "TaskModel | ForgeOperationModel | None":
    """A decision the caller may see, or None — "not a decision" included

    (issue #6, extended by #79/#80 for the forge source). `decision_id` is
    the PUBLIC id (`forge_decision_public_id` prefixes a forge operation's;
    a task's own id is never prefixed) -- see this section's own
    module-level comment for why that makes the routing below unambiguous.

    A task that never required approval (`policy_level is None`) or a forge
    operation that was never gated (`kind` not in
    `_FORGE_DECISION_KIND_VALUES`, i.e. a READ) is not a decision; answering
    anything but the caller's usual `not_found` for either would tell a
    caller who probed a normal id through this resource that the id exists,
    which `get_task_for_projects` already treats as unsafe to confirm.
    """
    if is_forge_decision_id(decision_id):
        operation = await session.get(ForgeOperationModel, _forge_operation_id_from_decision_id(decision_id))
        if operation is None or operation.kind not in _FORGE_DECISION_KIND_VALUES:
            return None
        if project_ids is not None and operation.project_id not in project_ids:
            return None
        return operation
    task = await session.get(TaskModel, decision_id)
    if task is None or task.policy_level is None:
        return None
    if project_ids is not None and task.project_id not in project_ids:
        return None
    return task


# Modes `policy_level_for_mode` (shared/policy.py) buckets as `read` and as
# `controlled_write` (issue #7). It never returns `sensitive` for any real
# `TaskMode` value — that branch only exists as a fallback for a future mode —
# so the only way a task actually carries `sensitive` risk is the
# keyword-escalation path recorded on `approval_state` at creation
# (`create_task`). The risk filter below mirrors that: `sensitive` means
# "approval_state says so", and `read`/`controlled_write` mean "this mode, and
# not overridden to sensitive".
_READ_MODES = {TaskMode.ANALYZE.value, TaskMode.REVIEW.value, TaskMode.TEST.value}
_CONTROLLED_WRITE_MODES = {TaskMode.EDIT.value, TaskMode.IMPLEMENT.value}


def _mission_risk_filter_clause(risk: list[str]):
    """A WHERE clause matching missions whose derived risk is one of `risk`.

    Built at the query level, not applied after loading: filtering after
    loading is how a page's `hasMore` ends up describing rows the caller may
    not see (the same reasoning `list_tasks_page` documents for project scope).
    """
    clauses = []
    if PolicyLevel.SENSITIVE.value in risk:
        clauses.append(MissionModel.requested_policy == PolicyLevel.SENSITIVE.value)
    modes: set[str] = set()
    if PolicyLevel.READ.value in risk:
        modes |= _READ_MODES
    if PolicyLevel.CONTROLLED_WRITE.value in risk:
        modes |= _CONTROLLED_WRITE_MODES
    if modes:
        clauses.append(
            and_(
                MissionModel.requested_mode.in_(modes),
                or_(
                    MissionModel.requested_policy.is_(None),
                    MissionModel.requested_policy != PolicyLevel.SENSITIVE.value,
                ),
            )
        )
    return or_(*clauses) if clauses else None


# Coarse buckets over `MissionState`, for the mission-control "stage" filter.
MISSION_STAGE_STATES: dict[str, tuple[str, ...]] = {
    "pending": (MissionState.DRAFT.value, MissionState.PLANNING.value, MissionState.QUEUED.value, MissionState.SCHEDULED.value, MissionState.WAITING_EXECUTOR.value),
    "active": (
        MissionState.RUNNING.value,
        MissionState.TESTING.value,
        MissionState.REVIEWING.value,
        MissionState.WAITING_HUMAN.value,
        MissionState.BLOCKED.value,
        MissionState.PAUSED.value,
    ),
    "done": (
        MissionState.COMPLETED.value,
        MissionState.FAILED.value,
        MissionState.CANCELLED.value,
    ),
}


def mission_risk(mission: MissionModel) -> str:
    """The mission-control risk level for one durable mission."""
    if mission.requested_policy == PolicyLevel.SENSITIVE.value:
        return PolicyLevel.SENSITIVE.value
    if mission.requested_mode in _READ_MODES:
        return PolicyLevel.READ.value
    return PolicyLevel.CONTROLLED_WRITE.value


def mission_stage(mission: MissionModel) -> str:
    for stage, states in MISSION_STAGE_STATES.items():
        if mission.state in states:
            return stage
    return "done"


async def list_missions_page(
    session: AsyncSession,
    *,
    project_ids: list[str] | None,
    states: list[str] | None = None,
    risk: list[str] | None = None,
    blocked: bool | None = None,
    after: tuple[str, str] | None = None,
    limit: int = 50,
) -> list[MissionModel]:
    """Durable missions the caller may see, newest first.

    Same shape as `list_tasks_page`: `project_ids` of None is unrestricted
    (admin), an empty list means the caller sees nothing, and every filter is
    applied to the query rather than after loading. Over-fetches by one so the
    caller can report `hasMore` without a second COUNT.
    """
    statement = select(MissionModel)
    if project_ids is not None:
        if not project_ids:
            return []
        statement = statement.where(MissionModel.project_id.in_(project_ids))
    if states:
        statement = statement.where(MissionModel.state.in_(states))
    if risk:
        clause = _mission_risk_filter_clause(risk)
        if clause is not None:
            statement = statement.where(clause)
        else:
            return []
    if blocked is True:
        statement = statement.where(MissionModel.state.in_([MissionState.WAITING_HUMAN.value, MissionState.BLOCKED.value]))
    elif blocked is False:
        statement = statement.where(~MissionModel.state.in_([MissionState.WAITING_HUMAN.value, MissionState.BLOCKED.value]))
    if after is not None:
        created_at, mission_id = after
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        statement = statement.where(
            or_(
                MissionModel.created_at < created_at,
                and_(MissionModel.created_at == created_at, MissionModel.id < mission_id),
            )
        )
    statement = statement.order_by(MissionModel.created_at.desc(), MissionModel.id.desc()).limit(limit + 1)
    result = await session.execute(statement)
    return list(result.scalars())


async def list_task_events_page(
    session: AsyncSession,
    task_id: str,
    *,
    after: tuple[str, int] | None = None,
    limit: int = 50,
) -> list[AuditEventModel]:
    """A mission's timeline, oldest first — the order a narrative reads in (issue #7).

    Unlike `list_tasks_page` and `list_missions_page` (newest first, matching
    the sessions list convention), a timeline is read forward from creation.
    Over-fetches by one, same convention as every other collection here.
    """
    statement = select(AuditEventModel).where(
        AuditEventModel.entity_type == "task", AuditEventModel.entity_id == task_id
    )
    if after is not None:
        created_at, event_id = after
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        statement = statement.where(
            or_(
                AuditEventModel.created_at > created_at,
                and_(AuditEventModel.created_at == created_at, AuditEventModel.id > event_id),
            )
        )
    statement = statement.order_by(AuditEventModel.created_at.asc(), AuditEventModel.id.asc()).limit(limit + 1)
    result = await session.execute(statement)
    return list(result.scalars())


# --------------------------------------------------------------------------
# The mobile event stream (issue #13) — the same `audit_events` rows, derived
# a project at a time. See gateway/app/services/event_types.py for which rows
# become events and gateway/app/api/routes/events.py for the transport.
# --------------------------------------------------------------------------


def _event_project_expression():
    """The project an audit row belongs to, derived from the entity it names.

    `audit_events` has no `project_id` column and is not getting one: adding it
    would need a backfill of every historical row and would leave two answers to
    the same question, one of which can go stale. The four entity tables all
    carry `project_id` already, so the derivation is a `CASE` over correlated
    subqueries — one expression, used for both the SELECT list and the WHERE.

    That reuse is the point. Authorization for this stream is "the caller may
    see this project", and `docs/api/README.md` requires project scope be
    enforced **on the query**: filtering after loading is how `hasMore` ends up
    describing rows the caller may not see. An entity type not listed here
    yields NULL and is refused by the `IS NOT NULL` guard in the query below —
    fail-closed, so a future entity type is invisible until someone teaches this
    function where its project lives.
    """
    return case(
        (
            AuditEventModel.entity_type == "task",
            select(TaskModel.project_id).where(TaskModel.id == AuditEventModel.entity_id).scalar_subquery(),
        ),
        (
            AuditEventModel.entity_type == "epic",
            select(EpicModel.project_id).where(EpicModel.id == AuditEventModel.entity_id).scalar_subquery(),
        ),
        (
            AuditEventModel.entity_type == "issue",
            select(IssueModel.project_id).where(IssueModel.id == AuditEventModel.entity_id).scalar_subquery(),
        ),
        (
            AuditEventModel.entity_type == "conversation",
            select(ConversationModel.project_id)
            .where(ConversationModel.id == AuditEventModel.entity_id)
            .scalar_subquery(),
        ),
        else_=null(),
    )


async def list_mobile_events_page(
    session: AsyncSession,
    *,
    project_ids: list[str] | None,
    entity_types: Sequence[str],
    audit_event_types: Sequence[str],
    after: int | None = None,
    limit: int = 50,
) -> list[tuple[AuditEventModel, str]]:
    """Deliverable audit rows after `after`, oldest first, with their project.

    Oldest first and keyed on the autoincrement `id`, which is what makes resume
    exact: the client's last acknowledged id is the whole cursor, it survives a
    reconnect with no server-side session, and `id > after` cannot deliver a row
    twice or skip one. `created_at` is deliberately not part of the ordering —
    two rows written in the same millisecond would tie, and a tie in a resume key
    is a duplicate or a loss.

    `project_ids=None` means an admin: no project restriction. An **empty list**
    means a principal with no projects and must match nothing — collapsing the
    two is the one-character mistake `docs/api/README.md` warns about, so it is
    written as an explicit `is not None` rather than as a truthiness test.

    Rows whose project cannot be derived are dropped for **every** caller,
    admins included: an event that belongs to no project cannot be shown as
    belonging to one, and delivering it would be the only path on this endpoint
    that is not covered by a project check.

    Over-fetches by one, same convention as every other collection here.
    """
    statement = select(AuditEventModel, _event_project_expression().label("project_id"))
    statement = _restrict_to_visible_events(
        statement,
        project_ids=project_ids,
        entity_types=entity_types,
        audit_event_types=audit_event_types,
    )
    if after is not None:
        statement = statement.where(AuditEventModel.id > after)
    statement = statement.order_by(AuditEventModel.id.asc()).limit(limit + 1)
    result = await session.execute(statement)
    return [(row[0], row[1]) for row in result.all()]


def _restrict_to_visible_events(
    statement,
    *,
    project_ids: list[str] | None,
    entity_types: Sequence[str],
    audit_event_types: Sequence[str],
):
    """Every guard that decides whether one audit row is visible to one caller.

    Factored out so the page query and the *gap* queries below cannot answer
    different questions about the same row. They did: `audit_cursor_status` and
    `oldest_audit_event_id` were written against the whole table while the page
    was correctly scoped, which made the `gap` block a one-bit oracle over rows
    the caller may never see — a project-scoped token could watch the signal
    flip and learn that *some* audit row had been written, including the
    operator's sign-in, and binary-search `?after=` for the global newest id
    (council round 1, the adversarial user). The fix is not "scope the two other
    queries as well" but "there is one predicate, and everything uses it".
    """
    project_expression = _event_project_expression()
    statement = (
        statement.where(AuditEventModel.entity_type.in_(list(entity_types)))
        .where(AuditEventModel.event_type.in_(list(audit_event_types)))
        .where(project_expression.is_not(None))
    )
    if project_ids is not None:
        statement = statement.where(project_expression.in_(project_ids))
    return statement


# What `audit_cursor_status` returns. Constants rather than bare strings: the
# value reaches the client in a `stream.gap` frame, so a typo would be a
# contract violation that nothing catches.
CURSOR_OK = "ok"
CURSOR_BEYOND_RETENTION = "beyond_retention"
CURSOR_AHEAD = "cursor_ahead"


async def audit_cursor_status(
    session: AsyncSession,
    after: int,
    *,
    project_ids: list[str] | None,
    entity_types: Sequence[str],
    audit_event_types: Sequence[str],
) -> str:
    """Whether resuming from `after` can be done without a silent gap.

    Issue #13's acceptance criterion is that reconnection does not *silently*
    lose events — not that no event is ever lost, which no retention policy can
    promise. This is the signal that keeps the loss from being silent.

    **Answered over the caller's own events, never the whole table.** The scope
    arguments are not optional and there is no unscoped default, because the
    unscoped version of this function was an information leak rather than a
    looser answer: every caller's `gap` block moved whenever *any* audit row was
    written anywhere in the system, so a project-scoped token could detect the
    operator's sign-in, a revocation, or another tenant's activity — the exact
    events this surface excludes by construction — and could binary-search
    `?after=` for the global newest id (council round 1, the adversarial user).

    Scoping it also makes the answer *more* correct, not less. The question a
    resuming client is asking is "can my position still be continued from", and
    its position is an id from this feed. An id from someone else's feed is not
    a position this client can hold.

    A resume cursor is always an id this gateway handed out, so the row it names
    exists unless something removed it. Three cases:

    - the row is still there and still visible, or `after` is 0 (start from the
      beginning) — nothing was lost;
    - the row is gone and this feed has moved past it — rows between the
      client's position and the oldest surviving one were removed, so the client
      must re-read rather than assume continuity (`beyond_retention`);
    - `after` is beyond the newest id in this feed — the cursor came from
      another deployment, or this database was restored from a backup older than
      the client. Left unsignalled, the stream would simply never deliver
      anything again, which is the same silence in the other direction
      (`cursor_ahead`).

    Note what this build's retention actually does:
    `purge_expired_audit_events` deletes `entity_type == "auth"` rows and
    nothing else, so **no domain event has ever been purged here** and
    `beyond_retention` cannot be reached in production today. The check exists
    so that a future retention policy over domain rows — an operator decision
    this code does not make — cannot cause a silent loss the day it is enabled.
    """
    if after <= 0:
        return CURSOR_OK
    visible = _restrict_to_visible_events(
        select(AuditEventModel.id),
        project_ids=project_ids,
        entity_types=entity_types,
        audit_event_types=audit_event_types,
    )
    exists = await session.execute(visible.where(AuditEventModel.id == after).limit(1))
    if exists.scalars().first() is not None:
        return CURSOR_OK
    newest = (await session.execute(select(func.max(visible.subquery().c.id)))).scalar()
    if newest is None or after > newest:
        return CURSOR_AHEAD
    return CURSOR_BEYOND_RETENTION


async def oldest_audit_event_id(
    session: AsyncSession,
    *,
    project_ids: list[str] | None,
    entity_types: Sequence[str],
    audit_event_types: Sequence[str],
) -> int | None:
    """Lowest id still in **this caller's** feed, reported alongside a gap.

    A client that learns it fell behind still has to know where to restart from;
    "you lost some" with no position leaves it guessing. Scoped for the same
    reason `audit_cursor_status` is: unscoped, this returned the global minimum
    audit id to anyone holding a read token.
    """
    visible = _restrict_to_visible_events(
        select(AuditEventModel.id),
        project_ids=project_ids,
        entity_types=entity_types,
        audit_event_types=audit_event_types,
    )
    return (await session.execute(select(func.min(visible.subquery().c.id)))).scalar()


# --------------------------------------------------------------------------
# Notification preferences (issue #13) — recorded intent for a push transport
# this build does not have. See gateway/app/api/routes/notifications.py.
# --------------------------------------------------------------------------


async def get_notification_preference(
    session: AsyncSession, user_id: str
) -> NotificationPreferenceModel | None:
    return await session.get(NotificationPreferenceModel, user_id)


async def set_notification_preference(
    session: AsyncSession,
    *,
    user_id: str,
    event_types: list[str],
    push_enabled: bool,
) -> NotificationPreferenceModel:
    """Replace one actor's preferences wholesale, creating the row if absent.

    A full replacement rather than a merge: the resource is a single document
    owned by one actor, `PUT` is what the contract publishes, and a partial
    update would need a `PATCH` and an `If-Match` for a resource nothing else
    can mutate. See `routes/notifications.py` for why there is no `ETag` here.
    """
    now = datetime.now(timezone.utc)
    row = await session.get(NotificationPreferenceModel, user_id)
    if row is None:
        row = NotificationPreferenceModel(user_id=user_id, updated_at=now)
        session.add(row)
    row.event_types_json = json.dumps(sorted(set(event_types)), ensure_ascii=True)
    row.push_enabled = push_enabled
    row.updated_at = now
    await record_event(
        session,
        NOTIFICATION_ENTITY_TYPE,
        user_id,
        "notification.preferences_updated",
        {"event_type_count": len(set(event_types)), "push_enabled": push_enabled},
    )
    await session.commit()
    await session.refresh(row)
    return row


# --------------------------------------------------------------------------
# Epics and issues (issue #8) — provider-neutral planning entities owned by
# this gateway. See gateway/app/services/issue_types.py's module docstring
# for why they are not part of the executor protocol.
# --------------------------------------------------------------------------


def _normalize_labels(labels: list[str] | None) -> list[str]:
    if not labels:
        return []
    # Ordered de-dupe: a client that sends the same label twice should not see
    # it twice on every future read.
    seen: dict[str, None] = {}
    for label in labels:
        cleaned = label.strip()
        if cleaned:
            seen.setdefault(cleaned, None)
    return list(seen)


async def _validate_dependencies(
    session: AsyncSession, *, project_id: str, issue_id: str | None, dependencies: list[str]
) -> list[str]:
    """The de-duplicated dependency ids, or raise if any is not usable.

    An issue cannot depend on itself, and every dependency must be an issue in
    the same project — a dependency the caller cannot see would leak that
    identifier's existence into a project they have no access to.
    """
    ordered = list(dict.fromkeys(dependencies))
    if issue_id is not None and issue_id in ordered:
        raise IssuePlanningError("/dependencies", "self_dependency", "An issue cannot depend on itself.")
    if not ordered:
        return []
    result = await session.execute(
        select(IssueModel.id, IssueModel.project_id).where(IssueModel.id.in_(ordered))
    )
    found = {row.id: row.project_id for row in result}
    missing = [dep for dep in ordered if dep not in found]
    wrong_project = [dep for dep in ordered if dep in found and found[dep] != project_id]
    if missing or wrong_project:
        raise IssuePlanningError(
            "/dependencies",
            "unknown_issue",
            "Every dependency must be an existing issue in the same project.",
        )
    return ordered


async def create_epic(
    session: AsyncSession,
    *,
    project_id: str,
    title: str,
    description: str | None,
    status: str | None,
    actor_user_id: str,
    actor_email: str | None,
) -> EpicModel:
    project = await session.get(ProjectModel, project_id)
    if project is None or not project.enabled:
        raise IssuePlanningError("/projectId", "unknown_project", "No such project.")
    title = title.strip()
    if not title:
        raise IssuePlanningError("/title", "required", "title must not be empty.")
    status = status or DEFAULT_EPIC_STATUS
    if status not in EPIC_STATUSES:
        raise IssuePlanningError("/status", "invalid_status", f"status must be one of {sorted(EPIC_STATUSES)}.")
    now = datetime.now(timezone.utc)
    epic = EpicModel(
        id=str(uuid4()),
        project_id=project_id,
        title=title,
        description=description,
        status=status,
        created_by_user_id=actor_user_id,
        created_by_email=actor_email,
        created_at=now,
        updated_at=now,
    )
    session.add(epic)
    await record_event(
        session, "epic", epic.id, "epic.created",
        {"project_id": project_id, "status": status, "actor_id": actor_user_id},
    )
    await session.commit()
    await session.refresh(epic)
    return epic


async def get_epic(session: AsyncSession, epic_id: str) -> EpicModel | None:
    return await session.get(EpicModel, epic_id)


async def get_epic_for_projects(
    session: AsyncSession, epic_id: str, project_ids: list[str] | None
) -> EpicModel | None:
    """An epic the caller may see, or None. Mirrors `get_task_for_projects`."""
    epic = await session.get(EpicModel, epic_id)
    if epic is None:
        return None
    if project_ids is not None and epic.project_id not in project_ids:
        return None
    return epic


async def list_epics_page(
    session: AsyncSession,
    *,
    project_id: str,
    status: list[str] | None = None,
    after: tuple[str, str] | None = None,
    limit: int = 50,
) -> list[EpicModel]:
    """Epics in one project, newest first, over-fetched by one.

    Scoped to a single `project_id` rather than a caller's whole visible set:
    the route already checked that project against `visible_projects` before
    calling this, the same order sessions.py enforces project scope in the
    query rather than after loading.
    """
    statement = select(EpicModel).where(EpicModel.project_id == project_id)
    if status:
        statement = statement.where(EpicModel.status.in_(status))
    if after is not None:
        created_at, epic_id = after
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        statement = statement.where(
            or_(
                EpicModel.created_at < created_at,
                and_(EpicModel.created_at == created_at, EpicModel.id < epic_id),
            )
        )
    statement = statement.order_by(EpicModel.created_at.desc(), EpicModel.id.desc()).limit(limit + 1)
    result = await session.execute(statement)
    return list(result.scalars())


# Sentinel distinguishing "field omitted" from "field explicitly set to null"
# for the partial-update functions below (`update_epic`, `update_issue`).
# `None` cannot serve: `description`, `assignee_user_id` and the like are
# nullable columns a caller may legitimately want to clear.
UNSET = object()


async def update_epic(
    session: AsyncSession,
    epic_id: str,
    *,
    title: object = UNSET,
    description: object = UNSET,
    status: object = UNSET,
    actor_user_id: str,
    actor_email: str | None,
) -> EpicModel:
    """Change title, description or status. Mirrors `update_issue` below --

    same `UNSET` sentinel, same revision bump, same audit event shape. An epic
    has no `labels` or `dependencies`, so it does not need the parts of
    `update_issue` that exist only for those.
    """
    epic = await session.get(EpicModel, epic_id)
    if epic is None:
        raise ValueError("unknown_epic")

    if title is not UNSET:
        cleaned = (title or "").strip()
        if not cleaned:
            raise IssuePlanningError("/title", "required", "title must not be empty.")
        epic.title = cleaned
    if description is not UNSET:
        epic.description = description
    if status is not UNSET:
        if status not in EPIC_STATUSES:
            raise IssuePlanningError(
                "/status", "invalid_status", f"status must be one of {sorted(EPIC_STATUSES)}."
            )
        epic.status = status

    epic.updated_by_user_id = actor_user_id
    epic.updated_by_email = actor_email
    epic.updated_at = datetime.now(timezone.utc)
    epic.revision += 1
    await record_event(
        session, "epic", epic.id, "epic.updated",
        {"actor_id": actor_user_id, "status": epic.status},
    )
    await session.commit()
    await session.refresh(epic)
    return epic


async def create_issue(
    session: AsyncSession,
    *,
    project_id: str,
    epic_id: str | None,
    title: str,
    description: str | None,
    status: str | None,
    priority: str | None,
    labels: list[str] | None,
    assignee_user_id: str | None,
    assignee_email: str | None,
    dependencies: list[str] | None,
    blocked_reason: str | None,
    actor_user_id: str,
    actor_email: str | None,
) -> IssueModel:
    project = await session.get(ProjectModel, project_id)
    if project is None or not project.enabled:
        raise IssuePlanningError("/projectId", "unknown_project", "No such project.")
    title = title.strip()
    if not title:
        raise IssuePlanningError("/title", "required", "title must not be empty.")
    status = status or DEFAULT_ISSUE_STATUS
    if status not in ISSUE_STATUSES:
        raise IssuePlanningError("/status", "invalid_status", f"status must be one of {sorted(ISSUE_STATUSES)}.")
    priority = priority or DEFAULT_ISSUE_PRIORITY
    if priority not in ISSUE_PRIORITIES:
        raise IssuePlanningError(
            "/priority", "invalid_priority", f"priority must be one of {sorted(ISSUE_PRIORITIES)}."
        )
    if epic_id is not None:
        epic = await session.get(EpicModel, epic_id)
        if epic is None or epic.project_id != project_id:
            raise IssuePlanningError("/epicId", "unknown_epic", "epicId must name an epic in the same project.")
    ordered_dependencies = await _validate_dependencies(
        session, project_id=project_id, issue_id=None, dependencies=dependencies or []
    )
    now = datetime.now(timezone.utc)
    issue = IssueModel(
        id=str(uuid4()),
        project_id=project_id,
        epic_id=epic_id,
        title=title,
        description=description,
        status=status,
        priority=priority,
        labels_json=json.dumps(_normalize_labels(labels), ensure_ascii=True),
        assignee_user_id=assignee_user_id,
        assignee_email=assignee_email,
        dependencies_json=json.dumps(ordered_dependencies, ensure_ascii=True),
        blocked_reason=blocked_reason,
        created_by_user_id=actor_user_id,
        created_by_email=actor_email,
        created_at=now,
        updated_at=now,
    )
    session.add(issue)
    await record_event(
        session, "issue", issue.id, "issue.created",
        {"project_id": project_id, "epic_id": epic_id, "status": status, "actor_id": actor_user_id},
    )
    await session.commit()
    await session.refresh(issue)
    return issue


async def get_issue(session: AsyncSession, issue_id: str) -> IssueModel | None:
    return await session.get(IssueModel, issue_id)


async def get_issue_for_projects(
    session: AsyncSession, issue_id: str, project_ids: list[str] | None
) -> IssueModel | None:
    issue = await session.get(IssueModel, issue_id)
    if issue is None:
        return None
    if project_ids is not None and issue.project_id not in project_ids:
        return None
    return issue


async def list_issues_page(
    session: AsyncSession,
    *,
    project_id: str,
    status: list[str] | None = None,
    priority: list[str] | None = None,
    epic_id: str | None = None,
    assignee_user_id: str | None = None,
    after: tuple[str, str] | None = None,
    limit: int = 50,
) -> list[IssueModel]:
    statement = select(IssueModel).where(IssueModel.project_id == project_id)
    if status:
        statement = statement.where(IssueModel.status.in_(status))
    if priority:
        statement = statement.where(IssueModel.priority.in_(priority))
    if epic_id is not None:
        statement = statement.where(IssueModel.epic_id == epic_id)
    if assignee_user_id is not None:
        statement = statement.where(IssueModel.assignee_user_id == assignee_user_id)
    if after is not None:
        created_at, issue_id = after
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        statement = statement.where(
            or_(
                IssueModel.created_at < created_at,
                and_(IssueModel.created_at == created_at, IssueModel.id < issue_id),
            )
        )
    statement = statement.order_by(IssueModel.created_at.desc(), IssueModel.id.desc()).limit(limit + 1)
    result = await session.execute(statement)
    return list(result.scalars())


async def update_issue(
    session: AsyncSession,
    issue_id: str,
    *,
    title: object = UNSET,
    description: object = UNSET,
    status: object = UNSET,
    priority: object = UNSET,
    labels: object = UNSET,
    assignee_user_id: object = UNSET,
    assignee_email: object = UNSET,
    dependencies: object = UNSET,
    blocked_reason: object = UNSET,
    actor_user_id: str,
    actor_email: str | None,
) -> IssueModel:
    issue = await session.get(IssueModel, issue_id)
    if issue is None:
        raise ValueError("unknown_issue")

    if title is not UNSET:
        cleaned = (title or "").strip()
        if not cleaned:
            raise IssuePlanningError("/title", "required", "title must not be empty.")
        issue.title = cleaned
    if description is not UNSET:
        issue.description = description
    if status is not UNSET:
        if status not in ISSUE_STATUSES:
            raise IssuePlanningError(
                "/status", "invalid_status", f"status must be one of {sorted(ISSUE_STATUSES)}."
            )
        issue.status = status
    if priority is not UNSET:
        if priority not in ISSUE_PRIORITIES:
            raise IssuePlanningError(
                "/priority", "invalid_priority", f"priority must be one of {sorted(ISSUE_PRIORITIES)}."
            )
        issue.priority = priority
    if labels is not UNSET:
        issue.labels_json = json.dumps(_normalize_labels(labels), ensure_ascii=True)
    if assignee_user_id is not UNSET:
        issue.assignee_user_id = assignee_user_id
    if assignee_email is not UNSET:
        issue.assignee_email = assignee_email
    if dependencies is not UNSET:
        ordered = await _validate_dependencies(
            session, project_id=issue.project_id, issue_id=issue.id, dependencies=dependencies or []
        )
        issue.dependencies_json = json.dumps(ordered, ensure_ascii=True)
    if blocked_reason is not UNSET:
        issue.blocked_reason = blocked_reason

    issue.updated_by_user_id = actor_user_id
    issue.updated_by_email = actor_email
    issue.updated_at = datetime.now(timezone.utc)
    issue.revision += 1
    await record_event(
        session, "issue", issue.id, "issue.updated",
        {"actor_id": actor_user_id, "status": issue.status, "priority": issue.priority},
    )
    await session.commit()
    await session.refresh(issue)
    return issue


async def link_issue_to_epic(
    session: AsyncSession,
    *,
    issue_id: str,
    epic_id: str,
    actor_user_id: str,
    actor_email: str | None,
) -> IssueModel:
    """Attach `issue_id` to `epic_id`. Both must already exist in one project.

    Callers check project visibility on the issue (and load the epic) before
    this runs; the project match here is the invariant the write itself must
    never violate, independent of who is allowed to trigger it.
    """
    issue = await session.get(IssueModel, issue_id)
    if issue is None:
        raise ValueError("unknown_issue")
    epic = await session.get(EpicModel, epic_id)
    if epic is None or epic.project_id != issue.project_id:
        raise IssuePlanningError("/epicId", "unknown_epic", "epicId must name an epic in the same project.")

    issue.epic_id = epic_id
    issue.updated_by_user_id = actor_user_id
    issue.updated_by_email = actor_email
    issue.updated_at = datetime.now(timezone.utc)
    issue.revision += 1
    await record_event(
        session, "issue", issue.id, "issue.linked_to_epic",
        {"epic_id": epic_id, "actor_id": actor_user_id},
    )
    await session.commit()
    await session.refresh(issue)
    return issue


async def apply_epic_materialization(
    session: AsyncSession,
    *,
    epic_id: str,
    epic_path: str,
    epic_revision: int,
    written_paths: dict[str, str],
    issue_revisions: dict[str, int],
) -> EpicModel | None:
    """Records a successful `ISSUE_MATERIALIZE_RESULT` -- issue #78, Commit 2.

    Called from `gateway/app/main.py`'s `/agent/ws` loop, the same place
    `store_result` records a `TASK_RESULT`. `epic_path`/`epic_revision` and
    each entry of `written_paths`/`issue_revisions` come from the EXECUTOR's
    own report, never invented here -- this function only writes what it was
    told, the same posture `store_result` already has toward a task's
    outcome.

    `written_paths` covers EVERY file the executor wrote (`README.md` and
    `epic.md` included, at their bare keys) -- only the entries shaped
    `"issues/<issue_id>/<rest>"` (`gateway/app/services/issue_render.py`'s
    correlation-token convention, stripped and rewritten by
    `agent/codex_bridge_agent/issue_materialize.py` before the file was
    actually written) name an `IssueModel`; every other key is skipped below.
    The `<issue_id>` segment is parsed back out of the key rather than
    re-derived from the current issue list, which would be wrong if an issue
    was added, removed, or retitled between the original
    `publish_epic_to_repo` call and this (possibly much later, possibly
    post-restart) result.

    Returns `None`, without raising, for an epic that no longer exists (e.g.
    deleted between dispatch and result) -- there is nothing to record and no
    caller waiting synchronously on this, so a typed failure has no audience;
    logging that case is the caller's job, mirroring how `handle_task_ack`
    logs rather than raises on an unresolvable reference.
    """
    epic = await session.get(EpicModel, epic_id)
    if epic is None:
        return None
    epic.materialized_path = epic_path
    epic.materialized_revision = epic_revision

    for key, final_path in written_paths.items():
        if not key.startswith("issues/"):
            continue
        issue_id = key[len("issues/"):].split("/", 1)[0]
        issue = await session.get(IssueModel, issue_id)
        if issue is None:
            continue
        issue.materialized_path = final_path
        if issue_id in issue_revisions:
            issue.materialized_revision = issue_revisions[issue_id]

    await session.commit()
    await session.refresh(epic)
    return epic


# --------------------------------------------------------------------------
# Conversations (issue #10) — contextual threads linked to product entities.
# See gateway/app/services/conversation_types.py for the closed vocabulary of
# context reference types and why `artifact` is not among them.
# --------------------------------------------------------------------------


async def create_conversation(
    session: AsyncSession,
    *,
    project_id: str,
    title: str | None,
    context: list[dict],
    actor_user_id: str,
    actor_email: str | None,
) -> ConversationModel:
    """Create a conversation from an already-resolved, already-authorized context.

    Every entry in `context` has already been fetched through a
    `*_for_projects` getter by the route (mirroring `link_issue_to_epic`'s
    division of labour: the route resolves and authorizes, the store persists
    and re-checks the invariant the write itself must never violate). This
    function's own defense is that `project_id` names a real, enabled project
    — the same check `create_epic`/`create_issue` make — because a caller
    whose `allowed_projects` names a project the registry no longer has must
    still fail here rather than write an orphaned row.
    """
    project = await session.get(ProjectModel, project_id)
    if project is None or not project.enabled:
        raise ConversationPlanningError("/context", "unknown_project", "No such project.")
    if not context:
        raise ConversationPlanningError("/context", "required", "At least one context reference is required.")
    if title is not None:
        title = title.strip() or None

    now = datetime.now(timezone.utc)
    conversation = ConversationModel(
        id=str(uuid4()),
        project_id=project_id,
        title=title,
        context_json=json.dumps(context, ensure_ascii=True),
        created_by_user_id=actor_user_id,
        created_by_email=actor_email,
        created_at=now,
        last_activity_at=None,
    )
    session.add(conversation)
    await record_event(
        session, "conversation", conversation.id, "conversation.created",
        {"project_id": project_id, "actor_id": actor_user_id, "context": context},
    )
    # The creator starts caught up: they were just looking at what they wrote,
    # so an empty conversation must not open already "unread" for its own author.
    session.add(
        ConversationReadStateModel(conversation_id=conversation.id, user_id=actor_user_id, last_read_at=now)
    )
    await session.commit()
    await session.refresh(conversation)
    return conversation


async def get_conversation(session: AsyncSession, conversation_id: str) -> ConversationModel | None:
    return await session.get(ConversationModel, conversation_id)


async def get_conversation_for_projects(
    session: AsyncSession, conversation_id: str, project_ids: list[str] | None
) -> ConversationModel | None:
    """A conversation the caller may see, or None. Mirrors `get_epic_for_projects`."""
    conversation = await session.get(ConversationModel, conversation_id)
    if conversation is None:
        return None
    if project_ids is not None and conversation.project_id not in project_ids:
        return None
    return conversation


async def list_conversations_page(
    session: AsyncSession,
    *,
    project_ids: list[str] | None,
    after: tuple[str, str] | None = None,
    limit: int = 50,
) -> list[ConversationModel]:
    """Conversations the caller may see, newest-created first, over-fetched by one.

    Ordered by `created_at`/`id` — creation order, never `last_activity_at`.
    A live-reordering feed is the opposite of the acceptance criterion
    ("pagination preserves stable ordering"): sorting by an activity
    timestamp would move a conversation's position in the list the moment a
    new message lands mid-pagination, which can skip or repeat rows across
    page fetches. `lastActivityAt` is still reported on every item; a client
    that wants "most recently active first" sorts the page client-side.
    """
    statement = select(ConversationModel)
    if project_ids is not None:
        if not project_ids:
            return []
        statement = statement.where(ConversationModel.project_id.in_(project_ids))
    if after is not None:
        created_at, conversation_id = after
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        statement = statement.where(
            or_(
                ConversationModel.created_at < created_at,
                and_(ConversationModel.created_at == created_at, ConversationModel.id < conversation_id),
            )
        )
    statement = statement.order_by(ConversationModel.created_at.desc(), ConversationModel.id.desc()).limit(limit + 1)
    result = await session.execute(statement)
    return list(result.scalars())


async def conversation_read_states(
    session: AsyncSession, *, user_id: str, conversation_ids: list[str]
) -> dict[str, datetime]:
    """`{conversation_id: last_read_at}` for one actor, over the given ids.

    One query for a whole page of conversations rather than one per row —
    the same reasoning `executors_by_project` gives for loading its whole
    small table at once instead of querying per project.
    """
    if not conversation_ids:
        return {}
    result = await session.execute(
        select(ConversationReadStateModel.conversation_id, ConversationReadStateModel.last_read_at).where(
            ConversationReadStateModel.user_id == user_id,
            ConversationReadStateModel.conversation_id.in_(conversation_ids),
        )
    )
    return {row.conversation_id: _as_utc(row.last_read_at) for row in result}


def conversation_unread(
    *, last_activity_at: datetime | None, last_read_at: datetime | None
) -> bool:
    """Whether an actor has unseen activity in a conversation.

    `last_activity_at` is `None` for a conversation with no messages yet —
    nothing to read, so never unread, regardless of who is asking. Otherwise
    unread when the actor has no read state at all, or their read state is
    older than the last message.
    """
    if last_activity_at is None:
        return False
    if last_read_at is None:
        return True
    return _as_utc(last_read_at) < _as_utc(last_activity_at)


async def mark_conversation_read(
    session: AsyncSession, *, conversation_id: str, user_id: str, at: datetime | None = None
) -> None:
    """Advance (never retreat) one actor's read cursor on one conversation.

    Never retreating matters for the sender's own cursor in
    `create_conversation_message`: two rapid sends must not let the second
    call's `now()` — which could, on a slow clock, read earlier than the
    first — undo the first call's own advancement.
    """
    # Normalized once, here: SQLite hands back a naive `created_at`/`last_read_at`
    # while Postgres hands back an aware one (same split `timestamps.utc_z`
    # documents), so comparing an unconverted `at` against `_as_utc(state.last_read_at)`
    # raised on SQLite the moment a caller passed a DB-sourced timestamp
    # (`routes/conversations.py`'s "newest message in this page").
    at = _as_utc(at or datetime.now(timezone.utc))
    state = await session.get(ConversationReadStateModel, (conversation_id, user_id))
    if state is None:
        session.add(ConversationReadStateModel(conversation_id=conversation_id, user_id=user_id, last_read_at=at))
    elif _as_utc(state.last_read_at) < at:
        state.last_read_at = at


async def create_conversation_message(
    session: AsyncSession,
    *,
    conversation_id: str,
    author_user_id: str,
    author_email: str | None,
    body: str,
    attachments: list[str] | None,
    now: datetime | None = None,
) -> ConversationMessageModel:
    """Append a message. Immutable once written — there is no update path.

    Bumps the conversation's `last_activity_at` and the sender's own read
    cursor in the same transaction: a client that just posted a message must
    not immediately see its own conversation reported as unread.
    """
    conversation = await session.get(ConversationModel, conversation_id)
    if conversation is None:
        raise ValueError("unknown_conversation")

    body = body.strip()
    if not body:
        raise ConversationPlanningError("/body", "required", "body must not be empty.")
    if len(body) > MAX_MESSAGE_BODY_LENGTH:
        raise ConversationPlanningError(
            "/body", "too_long", f"body must be at most {MAX_MESSAGE_BODY_LENGTH} characters."
        )
    normalized_attachments = list(dict.fromkeys(attachments or []))
    if len(normalized_attachments) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise ConversationPlanningError(
            "/attachments", "too_many",
            f"attachments must be at most {MAX_ATTACHMENTS_PER_MESSAGE} entries.",
        )
    for index, attachment_id in enumerate(normalized_attachments):
        if len(attachment_id) > MAX_ATTACHMENT_ID_LENGTH:
            raise ConversationPlanningError(
                f"/attachments/{index}", "too_long",
                f"attachment id must be at most {MAX_ATTACHMENT_ID_LENGTH} characters.",
            )

    now = now or datetime.now(timezone.utc)
    message = ConversationMessageModel(
        id=str(uuid4()),
        conversation_id=conversation_id,
        author_user_id=author_user_id,
        author_email=author_email,
        body=body,
        attachments_json=json.dumps(normalized_attachments, ensure_ascii=True),
        created_at=now,
    )
    session.add(message)
    conversation.last_activity_at = now
    await record_event(
        session, "conversation", conversation_id, "conversation.message_created",
        {"message_id": message.id, "actor_id": author_user_id, "attachments": len(normalized_attachments)},
    )
    await mark_conversation_read(session, conversation_id=conversation_id, user_id=author_user_id, at=now)
    await session.commit()
    await session.refresh(message)
    return message


async def list_conversation_messages_page(
    session: AsyncSession,
    *,
    conversation_id: str,
    after: tuple[str, str] | None = None,
    limit: int = 50,
) -> list[ConversationMessageModel]:
    """A conversation's messages, oldest first — the order a thread reads in.

    Same convention and same reasoning as `list_task_events_page`'s mission
    timeline: unlike the newest-first collection endpoints, a message thread
    is read forward from its start. Over-fetches by one, same as every other
    collection here.
    """
    statement = select(ConversationMessageModel).where(
        ConversationMessageModel.conversation_id == conversation_id
    )
    if after is not None:
        created_at, message_id = after
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        statement = statement.where(
            or_(
                ConversationMessageModel.created_at > created_at,
                and_(ConversationMessageModel.created_at == created_at, ConversationMessageModel.id > message_id),
            )
        )
    statement = statement.order_by(
        ConversationMessageModel.created_at.asc(), ConversationMessageModel.id.asc()
    ).limit(limit + 1)
    result = await session.execute(statement)
    return list(result.scalars())


# --------------------------------------------------------------------------
# WK-20260830-chatgpt-entry-provider-and-delivery: `start_development_task`
# support. The gateway never learns a project's real path
# (`docs/architecture.md`), so resolution here only ever picks a
# `project_id` -- it does not, and must not, touch the filesystem.
# --------------------------------------------------------------------------


class AmbiguousProjectReference(ValueError):
    """More than one project matched a `start_development_task` reference.

    Carries every candidate so the caller (the gateway's MCP handler) can
    report them and let ChatGPT ask the operator, instead of guessing.
    """

    def __init__(self, candidates: list[ProjectModel]):
        super().__init__("ambiguous_project")
        self.candidates = candidates


class AmbiguousNodeReference(ValueError):
    """More than one Bridge Node matched a conversational node reference.

    Node and executor are intentionally different domain concepts.  The MCP
    layer resolves the operator's machine name to a Node first, then chooses
    an executor connected to that node; it must never guess between two nodes
    whose human names share a prefix.
    """

    def __init__(self, candidates: list[NodeModel]):
        super().__init__("ambiguous_node")
        self.candidates = candidates


def _like_escape(text: str) -> str:
    """Escapes SQL LIKE wildcards in caller-supplied text before it is used

    in a `LIKE` pattern -- `resolve_project_reference`'s `text` comes from a
    ChatGPT-relayed request and is not otherwise constrained; a stray `%` or
    `_` in it must not change what the prefix match matches.
    """
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def resolve_project_reference(session: AsyncSession, text: str) -> ProjectModel:
    """Resolves "project Y" to exactly one registered project.

    Order: exact `project_id` -> exact `name` (case-insensitive) -> a unique
    case-insensitive prefix of either. Zero matches raises `ValueError`
    ("unknown_project"); more than one raises `AmbiguousProjectReference`
    naming every candidate. Never guesses between candidates.
    """
    text = text.strip()
    if not text:
        raise ValueError("unknown_project")

    exact = await session.get(ProjectModel, text)
    if exact is not None:
        return exact

    lowered = text.lower()
    result = await session.execute(select(ProjectModel).where(func.lower(ProjectModel.name) == lowered))
    name_matches = list(result.scalars())
    if len(name_matches) == 1:
        return name_matches[0]
    if len(name_matches) > 1:
        raise AmbiguousProjectReference(name_matches)

    pattern = f"{_like_escape(lowered)}%"
    result = await session.execute(
        select(ProjectModel).where(
            or_(
                func.lower(ProjectModel.id).like(pattern, escape="\\"),
                func.lower(ProjectModel.name).like(pattern, escape="\\"),
            )
        )
    )
    prefix_matches = list(result.scalars())
    if len(prefix_matches) == 1:
        return prefix_matches[0]
    if len(prefix_matches) > 1:
        raise AmbiguousProjectReference(prefix_matches)

    raise ValueError("unknown_project")


async def resolve_node_reference(session: AsyncSession, text: str) -> NodeModel:
    """Resolve an operator's machine name to exactly one Bridge Node.

    This deliberately mirrors `resolve_project_reference`: exact node id,
    exact display name (case-insensitive), then a unique case-insensitive
    prefix of either.  It resolves only identity; whether that node may run a
    particular project is a separate authorization check in the MCP handler.
    """
    text = text.strip()
    if not text:
        raise ValueError("unknown_node")

    exact = await session.get(NodeModel, text)
    if exact is not None:
        return exact

    lowered = text.lower()
    result = await session.execute(select(NodeModel).where(func.lower(NodeModel.display_name) == lowered))
    name_matches = list(result.scalars())
    if len(name_matches) == 1:
        return name_matches[0]
    if len(name_matches) > 1:
        raise AmbiguousNodeReference(name_matches)

    pattern = f"{_like_escape(lowered)}%"
    result = await session.execute(
        select(NodeModel).where(
            or_(
                func.lower(NodeModel.id).like(pattern, escape="\\"),
                func.lower(NodeModel.display_name).like(pattern, escape="\\"),
            )
        )
    )
    prefix_matches = list(result.scalars())
    if len(prefix_matches) == 1:
        return prefix_matches[0]
    if len(prefix_matches) > 1:
        raise AmbiguousNodeReference(prefix_matches)

    raise ValueError("unknown_node")


_ETA_SAMPLE_LIMIT = 50
_ETA_MIN_SAMPLES = 5
_ETA_LOOKBACK_DAYS = 90


async def _task_durations(
    session: AsyncSession, *, mode: str, project_id: str | None, engine: str | None
) -> list[float]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=_ETA_LOOKBACK_DAYS)
    statement = (
        select(TaskModel.started_at, TaskModel.completed_at)
        .where(TaskModel.state == TaskState.COMPLETED.value)
        .where(TaskModel.started_at.isnot(None))
        .where(TaskModel.completed_at.isnot(None))
        .where(TaskModel.created_at > cutoff)
        .where(TaskModel.mode == mode)
        .order_by(TaskModel.completed_at.desc())
        .limit(_ETA_SAMPLE_LIMIT)
    )
    if project_id is not None:
        statement = statement.where(TaskModel.project_id == project_id)
    if engine is not None:
        statement = statement.where(TaskModel.engine == engine)
    result = await session.execute(statement)
    return [
        (_as_utc(completed_at) - _as_utc(started_at)).total_seconds()
        for started_at, completed_at in result.all()
    ]


async def _estimate_duration_seconds(
    session: AsyncSession, *, project_id: str | None, mode: str, engine: str | None
) -> dict:
    """The median-of-history estimate itself, independent of any executor's

    queue. Factored out of `estimate_task_duration_seconds` so
    `_queue_wait_seconds` (issue #67's `queue_wait_seconds`) can ask the same
    widen-then-report-none-honestly question about a single RUNNING task's
    own project+mode+engine, instead of a second copy of this logic drifting
    from it.

    Median (not mean -- a single long timeout must not dominate) of
    `completed_at - started_at` over the last 50 completed tasks in the last
    90 days, narrowed by project+mode+engine when there is enough history and
    WIDENED (never invented) when there is not: drop engine, then project,
    then mode, in that order, before finally reporting no estimate at all
    (`eta_seconds: None`) rather than a number with no real basis behind it
    (council finding F29's "best available cost/usage evidence" failure, in
    miniature). `eta_sample_size` says exactly how many runs the number
    behind `eta_basis` actually rests on.
    """
    for basis, use_project, use_engine in (
        ("project+mode+engine", True, True),
        ("project+mode", True, False),
        ("mode", False, False),
    ):
        durations = await _task_durations(
            session,
            mode=mode,
            project_id=project_id if use_project else None,
            engine=engine if use_engine else None,
        )
        if len(durations) >= _ETA_MIN_SAMPLES:
            return {
                "eta_seconds": statistics.median(durations),
                "eta_basis": basis,
                "eta_sample_size": len(durations),
            }

    # Global fallback: any completed task at all, regardless of mode.
    cutoff = datetime.now(timezone.utc) - timedelta(days=_ETA_LOOKBACK_DAYS)
    result = await session.execute(
        select(TaskModel.started_at, TaskModel.completed_at)
        .where(TaskModel.state == TaskState.COMPLETED.value)
        .where(TaskModel.started_at.isnot(None))
        .where(TaskModel.completed_at.isnot(None))
        .where(TaskModel.created_at > cutoff)
        .order_by(TaskModel.completed_at.desc())
        .limit(_ETA_SAMPLE_LIMIT)
    )
    durations = [
        (_as_utc(completed_at) - _as_utc(started_at)).total_seconds()
        for started_at, completed_at in result.all()
    ]
    if durations:
        return {"eta_seconds": statistics.median(durations), "eta_basis": "global", "eta_sample_size": len(durations)}
    return {"eta_seconds": None, "eta_basis": "none", "eta_sample_size": 0}


async def _queue_wait_seconds(session: AsyncSession, executor_id: str) -> float | None:
    """Issue #67 Requirements: "If the target executor is at or over its

    concurrency limit, add the median remaining wall time of its currently
    RUNNING tasks and report it as a separate `queue_wait_seconds` field
    rather than folding it silently into `eta_seconds`."

    Returns `None` when `executor_id` is unknown, or is not currently at or
    over its `max_concurrent_tasks` -- the caller omits the field entirely in
    that case (WK-20260903-gh67-70-read-gaps test plan: "`queue_wait_seconds`
    present only when the executor is saturated"), rather than shipping
    `queue_wait_seconds: null` on every response whether or not a wait was
    ever in question.

    A RUNNING task's own "remaining wall time" is read the same way
    `eta_seconds` is: that task's own project+mode+engine median historical
    duration (via `_estimate_duration_seconds`, widening the same way),
    minus how long it has already run, floored at 0 so a task already past
    its typical duration reports "no time left" rather than a negative
    number. A RUNNING task with no historical basis at any level contributes
    nothing to the median -- never a fabricated remaining time -- the same
    null-when-unknown posture `_estimate_duration_seconds` takes for F29.
    """
    executor = await session.get(ExecutorModel, executor_id)
    if executor is None:
        return None
    max_concurrent = int(json.loads(executor.metadata_json).get("max_concurrent_tasks", 1))
    result = await session.execute(
        select(TaskModel.project_id, TaskModel.mode, TaskModel.engine, TaskModel.started_at)
        .where(TaskModel.executor_id == executor_id)
        .where(TaskModel.state == TaskState.RUNNING.value)
    )
    running = result.all()
    if len(running) < max_concurrent:
        return None
    now = datetime.now(timezone.utc)
    remaining: list[float] = []
    for r_project_id, r_mode, r_engine, r_started_at in running:
        if r_started_at is None:
            continue
        estimate = await _estimate_duration_seconds(session, project_id=r_project_id, mode=r_mode, engine=r_engine)
        if estimate["eta_seconds"] is None:
            continue
        elapsed = (now - _as_utc(r_started_at)).total_seconds()
        remaining.append(max(0.0, estimate["eta_seconds"] - elapsed))
    if not remaining:
        return None
    return statistics.median(remaining)


async def estimate_task_duration_seconds(
    session: AsyncSession, *, project_id: str, mode: str, engine: str, executor_id: str | None = None
) -> dict:
    """A duration estimate for `start_development_task`'s `eta_seconds`,

    additively exposed on `get_task_status`/`list_recent_tasks` too (issue
    #67 Scope / #70 Scope). See `_estimate_duration_seconds` for the
    estimate itself.

    `executor_id` is optional and additive: when given, and that executor is
    at or over its concurrency limit right now, the returned dict also
    carries `queue_wait_seconds` (see `_queue_wait_seconds`). Omitted
    entirely (not `None`) when `executor_id` is absent or the executor is
    not saturated, so a caller that never asked about queueing never sees
    the key.
    """
    estimate = await _estimate_duration_seconds(session, project_id=project_id, mode=mode, engine=engine)
    if executor_id is not None:
        queue_wait_seconds = await _queue_wait_seconds(session, executor_id)
        if queue_wait_seconds is not None:
            estimate = {**estimate, "queue_wait_seconds": queue_wait_seconds}
    return estimate


# Artifacts, Android builds and download tokens (issue #11).
#
# There is no producer. No executor message, no upload endpoint and no build
# hook writes an artifact row; `create_artifact` below is the only way one
# comes into existence, which today means a test fixture or an operator
# script. See `gateway/app/services/artifact_types.py` for why that is stated
# rather than implied, and `gateway/app/services/artifact_storage.py` for the
# confinement rule `storage_path` is held to.
# --------------------------------------------------------------------------


def _require(condition: bool, field: str, code: str, message: str) -> None:
    if not condition:
        raise ArtifactError(field, code, message)


def _validated_android(metadata: dict) -> dict:
    """The APK half of `create_artifact`, checked field by field.

    Separate from the artifact half so the two rules that matter — an `apk`
    carries this and nothing else does — read as one line at the call site
    instead of being spread through a long function.
    """
    package_name = str(metadata.get("package_name") or "").strip()
    _require(
        bool(PACKAGE_NAME_RE.match(package_name)),
        "/android/packageName",
        "invalid_package_name",
        "packageName must be a dotted Android application id.",
    )
    version_name = str(metadata.get("version_name") or "").strip()
    _require(
        bool(VERSION_RE.match(version_name)),
        "/android/versionName",
        "invalid_version",
        "versionName must match [A-Za-z0-9][A-Za-z0-9._+-]{0,63}.",
    )
    version_code = metadata.get("version_code")
    _require(
        isinstance(version_code, int) and not isinstance(version_code, bool) and version_code > 0,
        "/android/versionCode",
        "invalid_version_code",
        "versionCode must be a positive integer.",
    )
    environment = str(metadata.get("environment") or "").strip()
    _require(
        environment in ANDROID_ENVIRONMENTS,
        "/android/environment",
        "invalid_environment",
        f"environment must be one of {sorted(ANDROID_ENVIRONMENTS)}.",
    )
    min_sdk_version = metadata.get("min_sdk_version")
    _require(
        min_sdk_version is None
        or (isinstance(min_sdk_version, int) and not isinstance(min_sdk_version, bool) and min_sdk_version > 0),
        "/android/minSdkVersion",
        "invalid_min_sdk",
        "minSdkVersion must be a positive integer when present.",
    )
    changelog = metadata.get("changelog")
    _require(
        changelog is None or len(str(changelog)) <= MAX_CHANGELOG_LENGTH,
        "/android/changelog",
        "too_long",
        f"changelog may be at most {MAX_CHANGELOG_LENGTH} characters.",
    )
    return {
        "package_name": package_name,
        "version_name": version_name,
        "version_code": version_code,
        "environment": environment,
        "min_sdk_version": min_sdk_version,
        "changelog": changelog,
        # Raises `ArtifactError` itself, with its own pointer.
        "signing_fingerprint": normalize_fingerprint(str(metadata.get("signing_fingerprint") or "")),
    }


async def create_artifact(
    session: AsyncSession,
    *,
    project_id: str,
    artifact_type: str,
    name: str,
    size_bytes: int,
    sha256: str,
    origin: str,
    storage_path: str,
    version: str | None = None,
    content_type: str | None = None,
    retained_until: datetime | None = None,
    android: dict | None = None,
) -> ArtifactModel:
    """Record an artifact and, for an APK, its build metadata.

    Every rule this write must never violate lives here rather than at the
    caller (`design-standards.md` §3): the project must exist and be enabled,
    the vocabulary must be one of `artifact_types`', the checksum must be a real
    SHA-256, the name must be safe to put in a `Content-Disposition` header, and
    the storage path must be confined to the artifacts root. There is exactly
    one caller today; the guard is here so the second one cannot forget it.

    An `apk` **must** carry `android` and nothing else may: an APK with no
    metadata would appear in `GET /api/v1/builds/android` with nothing to show,
    and metadata on a log bundle describes nothing.
    """
    project = await session.get(ProjectModel, project_id)
    if project is None or not project.enabled:
        raise ArtifactError("/projectId", "unknown_project", "No such project.")

    _require(
        artifact_type in ARTIFACT_TYPES,
        "/type", "invalid_type", f"type must be one of {sorted(ARTIFACT_TYPES)}.",
    )
    _require(
        origin in ARTIFACT_ORIGINS,
        "/origin", "invalid_origin", f"origin must be one of {sorted(ARTIFACT_ORIGINS)}.",
    )
    cleaned_name = (name or "").strip()
    _require(
        bool(NAME_RE.match(cleaned_name)),
        "/name",
        "invalid_name",
        "name must match [A-Za-z0-9][A-Za-z0-9._-]{0,254} — it is served as a filename.",
    )
    _require(
        isinstance(size_bytes, int) and not isinstance(size_bytes, bool) and size_bytes >= 0,
        "/sizeBytes", "invalid_size", "sizeBytes must be a non-negative integer.",
    )
    checksum = (sha256 or "").strip().lower()
    _require(
        bool(SHA256_RE.match(checksum)),
        "/sha256", "invalid_checksum", "sha256 must be 64 lowercase hex characters.",
    )
    if version is not None:
        version = version.strip()
        _require(
            bool(VERSION_RE.match(version)),
            "/version", "invalid_version", "version must match [A-Za-z0-9][A-Za-z0-9._+-]{0,63}.",
        )
    media_type = (content_type or DEFAULT_CONTENT_TYPE).strip()
    _require(
        bool(CONTENT_TYPE_RE.match(media_type)),
        "/contentType",
        "invalid_content_type",
        "contentType must be a bare media type with no parameters.",
    )
    # Raises `ArtifactError` with its own pointer; returns the normalized form.
    relative_path = validate_storage_path(storage_path)

    if artifact_type == "apk":
        _require(android is not None, "/android", "required", "An apk artifact must carry Android build metadata.")
    else:
        _require(
            android is None,
            "/android",
            "not_applicable",
            "Android build metadata belongs only to an apk artifact.",
        )

    now = datetime.now(timezone.utc)
    artifact = ArtifactModel(
        id=str(uuid4()),
        project_id=project_id,
        type=artifact_type,
        name=cleaned_name,
        version=version,
        size_bytes=size_bytes,
        sha256=checksum,
        origin=origin,
        content_type=media_type,
        storage_path=relative_path,
        created_at=now,
        retained_until=retained_until,
    )
    session.add(artifact)
    if android is not None:
        fields = _validated_android(android)
        session.add(AndroidBuildModel(artifact_id=artifact.id, **fields))
    await record_event(
        session,
        "artifact",
        artifact.id,
        "artifact.recorded",
        # No `storage_path`. No endpoint reads `entity_type == "artifact"`
        # today — the mission timeline filters `entity_type == "task"` — so the
        # reader this protects is an operator with a database prompt, not a
        # response body. That is still a reader, and an internal path is
        # internal in front of both.
        {"project_id": project_id, "type": artifact_type, "origin": origin, "sha256": checksum},
    )
    await session.commit()
    await session.refresh(artifact)
    return artifact


def artifact_is_retained(artifact: ArtifactModel, now: datetime | None = None) -> bool:
    """Whether the artifact is still inside its retention window.

    A null `retained_until` means "kept until an operator removes it". Past the
    window the catalogue still lists the row — a client that shows a stale link
    deserves an explanation rather than a 404 — but no download token is minted
    and no bytes are served.
    """
    if artifact.retained_until is None:
        return True
    return _as_utc(artifact.retained_until) > (now or datetime.now(timezone.utc))


async def get_artifact_for_projects(
    session: AsyncSession, artifact_id: str, project_ids: list[str] | None
) -> ArtifactModel | None:
    """An artifact the caller may see, or None. Mirrors `get_conversation_for_projects`.

    None covers both "no such artifact" and "in a project you cannot see", and
    the route answers a single `404` for both — the probing-prevention rule
    every other resource in this contract follows.
    """
    artifact = await session.get(ArtifactModel, artifact_id)
    if artifact is None:
        return None
    if project_ids is not None and artifact.project_id not in project_ids:
        return None
    return artifact


async def list_artifacts_page(
    session: AsyncSession,
    *,
    project_ids: list[str] | None,
    types: list[str] | None = None,
    origins: list[str] | None = None,
    after: tuple[str, str] | None = None,
    limit: int = 50,
) -> list[ArtifactModel]:
    """Artifacts the caller may see, newest first, over-fetched by one.

    Project scope is applied to the query, never to the result: filtering after
    loading is how `page.hasMore` ends up describing rows the caller may not
    see (`gateway/app/api/auth.py`).
    """
    statement = select(ArtifactModel)
    if project_ids is not None:
        if not project_ids:
            return []
        statement = statement.where(ArtifactModel.project_id.in_(project_ids))
    if types:
        statement = statement.where(ArtifactModel.type.in_(types))
    if origins:
        statement = statement.where(ArtifactModel.origin.in_(origins))
    if after is not None:
        created_at, artifact_id = after
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        statement = statement.where(
            or_(
                ArtifactModel.created_at < created_at,
                and_(ArtifactModel.created_at == created_at, ArtifactModel.id < artifact_id),
            )
        )
    statement = statement.order_by(ArtifactModel.created_at.desc(), ArtifactModel.id.desc()).limit(limit + 1)
    result = await session.execute(statement)
    return list(result.scalars())


async def android_builds_for(
    session: AsyncSession, artifact_ids: list[str]
) -> dict[str, AndroidBuildModel]:
    """`{artifact_id: AndroidBuildModel}` for a whole page in one query.

    Same reasoning as `conversation_read_states`: one query for a page rather
    than one per row.
    """
    if not artifact_ids:
        return {}
    result = await session.execute(
        select(AndroidBuildModel).where(AndroidBuildModel.artifact_id.in_(artifact_ids))
    )
    return {row.artifact_id: row for row in result.scalars()}


async def get_android_build(session: AsyncSession, artifact_id: str) -> AndroidBuildModel | None:
    return await session.get(AndroidBuildModel, artifact_id)


async def list_android_builds_page(
    session: AsyncSession,
    *,
    project_ids: list[str] | None,
    environments: list[str] | None = None,
    package_name: str | None = None,
    after: tuple[str, str] | None = None,
    limit: int = 50,
) -> list[tuple[ArtifactModel, AndroidBuildModel]]:
    """APK artifacts with their build metadata, newest first, over-fetched by one.

    A join rather than "list artifacts, then look each one up": the filters
    (`environment`, `packageName`) live on the metadata table, and a filter
    applied after the page is chosen is a page that can come back short for a
    reason `hasMore` cannot describe.
    """
    statement = select(ArtifactModel, AndroidBuildModel).join(
        AndroidBuildModel, AndroidBuildModel.artifact_id == ArtifactModel.id
    )
    if project_ids is not None:
        if not project_ids:
            return []
        statement = statement.where(ArtifactModel.project_id.in_(project_ids))
    if environments:
        statement = statement.where(AndroidBuildModel.environment.in_(environments))
    if package_name:
        statement = statement.where(AndroidBuildModel.package_name == package_name)
    if after is not None:
        created_at, artifact_id = after
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        statement = statement.where(
            or_(
                ArtifactModel.created_at < created_at,
                and_(ArtifactModel.created_at == created_at, ArtifactModel.id < artifact_id),
            )
        )
    statement = statement.order_by(ArtifactModel.created_at.desc(), ArtifactModel.id.desc()).limit(limit + 1)
    result = await session.execute(statement)
    return [(artifact, build) for artifact, build in result.all()]


async def create_artifact_download_token(
    session: AsyncSession,
    *,
    artifact_id: str,
    user_id: str,
    token: str,
    expires_at: datetime,
    grant_id: str | None = None,
) -> ArtifactDownloadTokenModel:
    """Store the hash of a freshly minted download token.

    The plaintext is never persisted, exactly as with `create_oauth_access_token`
    — `shared.security.hash_token` is the same one-way function both use, so a
    reader of this table cannot download anything.

    Expired rows are swept here rather than by a scheduler, for the same reason
    `idempotency.purge_expired` sweeps at startup: this deployment has no
    scheduler, and a credential table nothing ever prunes grows forever.

    **Issuing it is audited**, under `AUTH_ENTITY_TYPE` and keyed by the actor,
    exactly as `issue_auth_grant` audits an access/refresh pair. This is a
    credential for bytes: an operator investigating a leaked APK has to be able
    to answer "who was authorized to fetch it, and when" from the audit trail,
    and a credential table whose rows are deleted as they expire cannot answer
    it. `auth` is the entity type on purpose rather than `artifact` — it is what
    puts these rows inside `purge_expired_audit_events`'s retention window, so
    the trail does not become the unbounded table this function's own sweep
    exists to avoid. The payload names the artifact and the expiry and never
    the token: writing a credential into the audit table would undo the hashing
    two lines below it.

    `grant_id` is which sign-in minted it, copied from the access token that
    authorized the mint, so `revoke_auth_grant` revokes exactly this grant's
    download credentials and no others. Null for the grantless browser-OAuth
    session, which is a value and not "unknown".
    """
    now = datetime.now(timezone.utc)
    await session.execute(
        delete(ArtifactDownloadTokenModel).where(ArtifactDownloadTokenModel.expires_at <= now)
    )
    item = ArtifactDownloadTokenModel(
        token_hash=hash_token(token),
        artifact_id=artifact_id,
        user_id=user_id,
        grant_id=grant_id,
        created_at=now,
        expires_at=expires_at,
    )
    session.add(item)
    await record_event(
        session,
        AUTH_ENTITY_TYPE,
        user_id,
        "auth.artifact_download_authorized",
        {"artifact_id": artifact_id, "expires_at": expires_at.isoformat()},
    )
    await session.commit()
    await session.refresh(item)
    return item


async def get_artifact_download_token(
    session: AsyncSession, token: str
) -> ArtifactDownloadTokenModel | None:
    """The live token row for `token`, or None when it is unknown or expired.

    Collapsing "never existed" and "expired" into one None is deliberate and is
    the same choice `get_oauth_access_token` makes: telling a holder which one
    happened tells them whether the credential was ever real.
    """
    item = await session.get(ArtifactDownloadTokenModel, hash_token(token))
    if item is None:
        return None
    if _as_utc(item.expires_at) <= datetime.now(timezone.utc):
        return None
    return item
