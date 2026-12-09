"""Authorize and atomically create exactly one bound Worker analysis."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.app.models.entities import (
    ExecutorModel, NodeModel, ProjectModel, WorkerExecutionGrantModel,
    WorkerIdentityModel, WorkerLeaseSerializationModel, WorkerMissionCorrelationModel,
    WorkerProjectLeaseModel, WorkerRequestModel,
)
from gateway.app.services import store
from gateway.app.services.worker_admission import canonical_digest, record_admission
from gateway.app.services.worker_dispatch_candidate import make_dispatch_candidate
from gateway.app.services.worker_execution_grants import grant_active
from gateway.app.services.worker_leases import lease_is_active
from gateway.app.services.worker_source_verification import require_github_source_tip
from shared.protocol import SubmitTaskRequest, TaskMode, TaskState


class WorkerDispatchDenied(ValueError):
    pass


async def serialize(session: AsyncSession) -> None:
    result = await session.execute(
        update(WorkerLeaseSerializationModel).where(WorkerLeaseSerializationModel.id == 1)
        .values(generation=WorkerLeaseSerializationModel.generation + 1)
    )
    if result.rowcount != 1:
        raise WorkerDispatchDenied("serialization_unavailable")


async def active_lease(session, worker_id, project_id, repository, control_branch, now):
    rows = (await session.execute(select(WorkerProjectLeaseModel).where(
        WorkerProjectLeaseModel.worker_id == worker_id,
        WorkerProjectLeaseModel.project_id == project_id,
        WorkerProjectLeaseModel.repository == repository,
        WorkerProjectLeaseModel.control_branch == control_branch,
    ))).scalars().all()
    return next((row for row in rows if lease_is_active(
        row, worker_id=worker_id, project_id=project_id, repository=repository,
        control_branch=control_branch, now=now)), None)


async def eligible_executor(session, project_id, node_id, repository, hub):
    project = await session.get(ProjectModel, project_id)
    node = await session.get(NodeModel, node_id)
    if not project or not project.enabled or not node or not node.enabled or node.admission_state != "enrolled":
        raise WorkerDispatchDenied("project_or_node_disabled")
    config = json.loads(project.config_json)
    if not isinstance(config.get("worker_repository"), str) or config["worker_repository"].lower() != repository.lower():
        raise WorkerDispatchDenied("repository_not_approved")
    rows = (await session.execute(select(ExecutorModel).where(
        ExecutorModel.node_id == node_id, ExecutorModel.enabled.is_(True)
    ))).scalars().all()
    if len(rows) != 1 or not hub.supports_worker_pin(rows[0].id):
        raise WorkerDispatchDenied("connected_pin_capable_executor_required")
    executor = rows[0]
    if project_id not in json.loads(executor.metadata_json).get("allowed_projects", []):
        raise WorkerDispatchDenied("executor_project_not_allowed")
    await store.require_active_node_project_authorization(session, executor, project, TaskMode.ANALYZE)
    if TaskMode.ANALYZE not in await store.effective_task_modes(session, executor, project):
        raise WorkerDispatchDenied("read_capability_required")
    return executor, config


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


async def admit_and_dispatch(session: AsyncSession, *, worker_id, envelope, repository,
                             control_branch, hub):
    # The serialized transaction owns admission and correlation identity checks.
    # An admission without an execution grant remains transport-only.
    project_id, request_id = envelope["project"], envelope["requestId"]
    digest = canonical_digest(envelope)
    async with session.begin():
        await serialize(session)
        worker = await session.get(WorkerIdentityModel, worker_id)
        if worker is None or not worker.enabled or worker.revoked_at is not None:
            raise WorkerDispatchDenied("worker_disabled")
        admission = await session.get(WorkerRequestModel, (project_id, request_id))
        if admission and (admission.worker_id != worker_id or admission.payload_sha256 != digest
                          or admission.state != "admitted" or admission.operation != envelope["operation"]
                          or admission.source_commit != envelope["source"]["commit"]):
            raise WorkerDispatchDenied("admission_identity_conflict")
        existing = await session.get(WorkerMissionCorrelationModel, (project_id, request_id))
        if existing:
            if (not admission or existing.worker_id != worker_id or existing.payload_sha256 != digest
                    or existing.repository != repository or control_branch != "codexbridge-control" or not existing.task_id
                    or existing.state != "created"):
                raise WorkerDispatchDenied("correlation_conflict")
            return {"requestId": request_id, "projectId": project_id, "state": "admitted",
                    "created": False, "taskId": existing.task_id, "dispatchState": "created"}
        lease = await active_lease(session, worker_id, project_id, repository, control_branch,
                                   datetime.now(timezone.utc))
        if lease is None:
            raise WorkerDispatchDenied("active_intake_lease_required")
        admission, created = await record_admission(
            session, worker=worker, envelope=envelope, project_allowed=True, commit=False)
        receipt = {"requestId": request_id, "projectId": project_id, "state": "admitted",
                   "created": created, "dispatchState": "not_authorized"}
        # Unsupported operations remain admitted but cannot execute.
        if envelope["operation"] != "analyze" or control_branch != "codexbridge-control":
            return receipt
        try:
            candidate = make_dispatch_candidate(envelope, activated_project=project_id)
            if candidate.source_branch == control_branch:
                raise WorkerDispatchDenied("control_branch_is_not_source")
            executor, config = await eligible_executor(session, project_id, candidate.node_id, repository, hub)
            now = datetime.now(timezone.utc)
            grants = (await session.execute(select(WorkerExecutionGrantModel).where(
                WorkerExecutionGrantModel.worker_id == worker_id,
                WorkerExecutionGrantModel.project_id == project_id,
                WorkerExecutionGrantModel.node_id == candidate.node_id,
            ))).scalars().all()
            grant = next((g for g in grants if grant_active(
                g, now=now, worker_id=worker_id, project_id=project_id, node_id=candidate.node_id,
                repository=repository, mode=TaskMode.ANALYZE)), None)
            if grant is None:
                return receipt
            await require_github_source_tip(candidate, approved_repository=repository)
            now = datetime.now(timezone.utc)
            if not lease_is_active(lease, worker_id=worker_id, project_id=project_id,
                                   repository=repository, control_branch=control_branch, now=now):
                return receipt
            if not grant_active(grant, now=now, worker_id=worker_id, project_id=project_id,
                                node_id=candidate.node_id, repository=repository, mode=TaskMode.ANALYZE):
                return receipt
        except (ValueError, KeyError):
            return receipt
        # No caller instruction, delivery, session continuation or write mode.
        task = await store.create_task(session, SubmitTaskRequest(
            executor_id=executor.id, project_id=project_id,
            instruction="Analyze the repository structure and summarize its components and findings.",
            mode=TaskMode.ANALYZE, timeout_seconds=min(600, int(config.get("max_timeout_seconds", 600))),
            expires_at=min(now + timedelta(minutes=15), utc(lease.expires_at), utc(grant.expires_at)),
            run_when_available=False,
        ), executor_online=hub.supports_worker_pin(executor.id), require_active_binding=True,
            requested_by_user_id=None, commit=False)
        if task.state != TaskState.QUEUED.value:
            raise WorkerDispatchDenied("unexpected_task_state")
        session.add(WorkerMissionCorrelationModel(
            project_id=project_id, request_id=request_id, worker_id=worker_id,
            payload_sha256=digest, source_commit=candidate.source_commit, grant_id=grant.id,
            node_id=candidate.node_id, repository=repository, mode="analyze",
            state="created", mission_id=task.mission_id, task_id=task.id, created_at=now,
        ))
        await session.flush()
        executor_id = executor.id
        receipt.update(taskId=task.id, dispatchState="created")
    # Only the transaction winner nudges the existing queue. No replay starts work.
    await hub.dispatch_available(executor_id)
    return receipt


async def pinned_payload(session, task, correlation, hub):
    """Recheck authority at actual queue dispatch, not just at creation."""
    now = datetime.now(timezone.utc)
    worker = await session.get(WorkerIdentityModel, correlation.worker_id)
    grant = await session.get(WorkerExecutionGrantModel, correlation.grant_id)
    if (not worker or not worker.enabled or worker.revoked_at is not None or not grant
            or not grant_active(grant, now=now, worker_id=correlation.worker_id,
                                project_id=correlation.project_id, node_id=correlation.node_id,
                                repository=correlation.repository, mode=TaskMode.ANALYZE)):
        raise WorkerDispatchDenied("worker_execution_revoked")
    # The current MVP has a single control branch per repository activation.
    leases = (await session.execute(select(WorkerProjectLeaseModel).where(
        WorkerProjectLeaseModel.worker_id == correlation.worker_id,
        WorkerProjectLeaseModel.project_id == correlation.project_id,
        WorkerProjectLeaseModel.repository == correlation.repository,
        WorkerProjectLeaseModel.control_branch == "codexbridge-control",
    ))).scalars().all()
    if not any(lease_is_active(l, worker_id=correlation.worker_id,
                   project_id=correlation.project_id, repository=correlation.repository,
                   control_branch="codexbridge-control", now=now) for l in leases):
        raise WorkerDispatchDenied("worker_intake_revoked")
    executor, _ = await eligible_executor(session, correlation.project_id, correlation.node_id,
                                          correlation.repository, hub)
    if (executor.id != task.executor_id or task.mode != "analyze" or task.delivery_json
            or task.session_id or correlation.state != "created"):
        raise WorkerDispatchDenied("worker_task_scope_changed")
    return {"request_id": correlation.request_id, "commit": correlation.source_commit,
            "repository": correlation.repository}
