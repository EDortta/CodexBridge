"""Authenticated Worker transport intake and authorized Gateway dispatch."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.app.api.errors import ApiError, UNAUTHENTICATED, PERMISSION_DENIED, VALIDATION_FAILED, CONFLICT
from gateway.app.db.session import get_session
from gateway.app.services.worker_admission import (
    WorkerAdmissionError, authenticated_worker,
)
from scripts.worker_request import InvalidControlRequest, validate_envelope

router = APIRouter(prefix="/control/worker-intake", tags=["worker-intake"])


class IntakeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repository: str = Field(min_length=3, max_length=255)
    controlBranch: str = Field(min_length=1, max_length=128)
    envelope: dict


@router.post("/requests", status_code=202)
async def intake_request(
    body: IntakeRequest,
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    worker = await authenticated_worker(session, x_worker_token)
    if worker is None:
        raise ApiError(status_code=401, code=UNAUTHENTICATED, message="Worker authentication required.")
    try:
        envelope = validate_envelope(body.envelope, activated_project=body.envelope.get("project"))
    except (InvalidControlRequest, TypeError, ValueError) as exc:
        raise ApiError(status_code=422, code=VALIDATION_FAILED, message="Invalid control request envelope.") from exc

    worker_id = worker.id
    await session.rollback()
    from gateway.app.main import hub
    from gateway.app.services.worker_dispatch import admit_and_dispatch, WorkerDispatchDenied

    try:
        return await admit_and_dispatch(session, worker_id=worker_id, envelope=envelope,
                                        repository=body.repository, control_branch=body.controlBranch, hub=hub)
    except (WorkerDispatchDenied, WorkerAdmissionError) as exc:
        conflict = "conflict" in str(exc)
        raise ApiError(status_code=409 if conflict else 403,
                       code=CONFLICT if conflict else PERMISSION_DENIED,
                       message="Worker request rejected.") from exc
