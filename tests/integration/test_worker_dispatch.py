"""Git envelope -> real intake/store/Hub -> pinned Agent -> MCP result."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agent.codex_bridge_agent.config import AgentSettings
from agent.codex_bridge_agent.service import AgentService
from gateway.app.api.routes.worker_intake import IntakeRequest, intake_request
from gateway.app.core.users import AuthenticatedPrincipal
from gateway.app.db.base import Base
from gateway.app.mcp.server import handle_mcp_call
from gateway.app.models.entities import (
    ExecutorModel, MissionModel, NodeModel, ProjectAuthorizationModel, ProjectModel,
    TaskModel, WorkerExecutionGrantModel, WorkerIdentityModel, WorkerLeaseSerializationModel,
    WorkerMissionCorrelationModel, WorkerProjectLeaseModel, WorkerRequestModel, WorkspaceBindingModel,
)
from gateway.app.services import store, worker_dispatch
from gateway.app.services.agent_hub import AgentHub
from shared.protocol import AgentEnvelope, ProjectRegistration, TaskState
from shared.security import hash_token

TOKEN = "x" * 48
REPO = "EDortta/CodexBridge"


class Socket:
    def __init__(self):
        self.messages = []

    async def send_json(self, value):
        self.messages.append(value)

    async def send(self, value):
        self.messages.append(json.loads(value))


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    root = tmp_path / "operator"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.com")
    git(root, "remote", "add", "origin", "git@github.com:" + REPO + ".git")
    (root / "source.txt").write_text("approved")
    git(root, "add", ".")
    git(root, "commit", "-qm", "approved")
    sha = git(root, "rev-parse", "HEAD")
    (root / "source.txt").write_text("newer commit")
    git(root, "commit", "-qam", "newer")
    (root / "source.txt").write_text("operator dirty work")
    engine = create_async_engine("sqlite+aiosqlite:///" + str(tmp_path / "db"))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc) - timedelta(minutes=1)
    async with factory.begin() as s:
        s.add_all([
            WorkerLeaseSerializationModel(id=1, generation=0),
            WorkerIdentityModel(id="w", token_hash=hash_token(TOKEN), enabled=True, created_at=now),
            WorkerIdentityModel(id="other", token_hash=hash_token("y"*48), enabled=True, created_at=now),
            NodeModel(id="devel3", display_name="devel3", enabled=True, created_at=now),
            ProjectModel(id="p", name="P", path=str(root), enabled=True,
                         config_json=json.dumps({"worker_repository": REPO, "allowed_modes": ["analyze"], "max_timeout_seconds": 600})),
            ExecutorModel(id="executor", node_id="devel3", display_name="devel3", enabled=True,
                          metadata_json='{"allowed_projects":["p"],"max_concurrent_tasks":1}'),
            WorkspaceBindingModel(id="binding", node_id="devel3", project_id="p",
                                  local_path=str(root), state="active", created_at=now, updated_at=now),
            ProjectAuthorizationModel(id="auth", node_id="devel3", project_id="p",
                                      capabilities_json='["read"]', granted_by="operator:admin", granted_at=now),
            WorkerProjectLeaseModel(id="lease", worker_id="w", project_id="p", repository=REPO,
                                    control_branch="codexbridge-control", authorized_by="operator:admin",
                                    enabled_at=now, expires_at=now + timedelta(hours=8)),
            WorkerExecutionGrantModel(id="grant", worker_id="w", project_id="p", node_id="devel3",
                                      repository=REPO, modes_json='["analyze"]', authorized_by="operator:admin",
                                      enabled_at=now, expires_at=now + timedelta(hours=8)),
        ])
    hub = AgentHub(factory)
    ws = Socket()
    await hub.register("executor", ws)
    hub.record_worker_pin("executor", ws, True)
    monkeypatch.setattr("gateway.app.main.hub", hub)
    verifier = AsyncMock()
    monkeypatch.setattr(worker_dispatch, "require_github_source_tip", verifier)
    body = IntakeRequest(repository=REPO, controlBranch="codexbridge-control", envelope={
        "schemaVersion": 1, "requestId": "r", "project": "p", "operation": "analyze",
        "source": {"branch": "development", "commit": sha},
        "targets": {"mode": "selected", "nodes": ["devel3"]}, "parameters": {},
    })
    yield factory, hub, ws, body, root, verifier
    await engine.dispose()


async def submit(factory, body, token=TOKEN):
    async with factory() as session:
        return await intake_request(body, x_worker_token=token, session=session)


async def count(factory, model):
    async with factory() as s:
        return (await s.execute(select(func.count()).select_from(model))).scalar_one()


@pytest.mark.asyncio
async def test_concurrent_replay_real_dispatch_agent_and_mcp(setup):
    factory, hub, ws, body, root, verifier = setup
    first, replay = await asyncio.gather(submit(factory, body), submit(factory, body))
    task_id = first["taskId"]
    assert replay["taskId"] == task_id
    assert {first["created"], replay["created"]} == {True, False}
    for model in (TaskModel, MissionModel, WorkerMissionCorrelationModel, WorkerRequestModel):
        assert await count(factory, model) == 1
    verifier.assert_awaited_once()
    assert verifier.call_args.args[0].source_commit == body.envelope["source"]["commit"]
    assert len(ws.messages) == 1
    dispatch = AgentEnvelope.model_validate(ws.messages[0])
    assert dispatch.payload["task_id"] == task_id
    assert dispatch.payload["mode"] == "analyze"
    assert "delivery" not in dispatch.payload

    agent = AgentService(AgentSettings(allow_workspace_write=True))
    agent.projects = {"p": ProjectRegistration(project_id="p", name="P", path=str(root))}
    class Runner:
        def mark_dispatched(self, _): pass
        def forget(self, _): pass
        async def run_task(self, **kwargs):
            assert kwargs["sandbox"] == "read-only"
            source = kwargs["project_root"]
            assert source != root
            assert git(source, "rev-parse", "HEAD") == body.envelope["source"]["commit"]
            assert (source / "source.txt").read_text() == "approved"
            return {"task_id": task_id, "final_state": "completed", "last_message": "Analysis complete", "no_changes": True}
    agent.runners._runners["codex"] = Runner()
    agent_ws = Socket()
    await agent._handle_dispatch(agent_ws, dispatch)
    result = agent_ws.messages[-1]["payload"]
    assert result["final_state"] == "completed"
    assert (root / "source.txt").read_text() == "operator dirty work"

    async with factory() as s:
        await store.store_result(s, task_id, result, TaskState.COMPLETED)
        principal = AuthenticatedPrincipal(user_id="admin", email="admin@example.com", roles=["admin"],
                                            allowed_projects=["p"], scopes=["codexbridge.read"])
        response = await handle_mcp_call({
            "jsonrpc": "2.0", "id": "read", "method": "tools/call",
            "params": {"name": "get_task_result", "arguments": {"task_id": task_id}},
        }, s, hub, principal)
        value = response["result"]["structuredContent"]
        assert value["state"] == "completed"
        assert value["worker_source"] == {**dispatch.payload["worker_source"], "verified": True}
        assert value["last_message"] == "Analysis complete"

    async with factory.begin() as s:
        (await s.get(WorkerExecutionGrantModel, "grant")).revoked_at = datetime.now(timezone.utc)
        (await s.get(WorkerProjectLeaseModel, "lease")).revoked_at = datetime.now(timezone.utc)
    assert (await submit(factory, body))["taskId"] == task_id
    assert await count(factory, TaskModel) == 1
    assert len(ws.messages) == 1
    body.envelope["source"]["commit"] = "f" * 40
    with pytest.raises(Exception) as error:
        await submit(factory, body)
    assert error.value.status_code == 409


@pytest.mark.parametrize("denial", ["grant", "lease", "binding", "capability", "source", "old_agent"])
@pytest.mark.asyncio
async def test_denials_never_create_task(setup, denial):
    factory, hub, ws, body, root, verifier = setup
    async with factory.begin() as s:
        if denial == "grant":
            (await s.get(WorkerExecutionGrantModel, "grant")).revoked_at = datetime.now(timezone.utc)
        elif denial == "lease":
            (await s.get(WorkerProjectLeaseModel, "lease")).revoked_at = datetime.now(timezone.utc)
        elif denial == "binding":
            (await s.get(WorkspaceBindingModel, "binding")).state = "missing"
        elif denial == "capability":
            (await s.get(ProjectAuthorizationModel, "auth")).capabilities_json = '["test"]'
        elif denial == "source":
            verifier.side_effect = ValueError("SHA mismatch")
        elif denial == "old_agent":
            hub.record_worker_pin("executor", ws, False)
    if denial == "lease":
        with pytest.raises(Exception) as error:
            await submit(factory, body)
        assert error.value.status_code == 403
    else:
        assert (await submit(factory, body))["dispatchState"] == "not_authorized"
    assert await count(factory, TaskModel) == 0
    assert await count(factory, WorkerMissionCorrelationModel) == 0
    assert not ws.messages


@pytest.mark.asyncio
async def test_identity_conflict(setup):
    factory, hub, ws, body, *_ = setup
    await submit(factory, body)
    with pytest.raises(Exception) as error:
        await submit(factory, body, "y" * 48)
    assert error.value.status_code == 409
    assert await count(factory, TaskModel) == 1


@pytest.mark.asyncio
async def test_task_creation_rollback(setup, monkeypatch):
    factory, hub, ws, body, *_ = setup
    actual = store.create_task
    async def fail_after_flush(*args, **kwargs):
        await actual(*args, **kwargs)
        raise RuntimeError("simulated crash")
    monkeypatch.setattr(store, "create_task", fail_after_flush)
    with pytest.raises(RuntimeError, match="simulated crash"):
        await submit(factory, body)
    for model in (WorkerRequestModel, TaskModel, MissionModel, WorkerMissionCorrelationModel):
        assert await count(factory, model) == 0
    assert not ws.messages


@pytest.mark.asyncio
async def test_queued_task_revalidated_after_grant_revocation(setup):
    factory, hub, ws, body, *_ = setup
    hub.running_tasks["executor"].add("busy")
    receipt = await submit(factory, body)
    assert not ws.messages
    async with factory.begin() as s:
        (await s.get(WorkerExecutionGrantModel, "grant")).revoked_at = datetime.now(timezone.utc)
    assert (await submit(factory, body))["taskId"] == receipt["taskId"]
    hub.running_tasks["executor"].clear()
    await hub.dispatch_available("executor")
    assert not ws.messages
    async with factory() as s:
        assert (await s.get(TaskModel, receipt["taskId"])).state == "failed"


@pytest.mark.asyncio
async def test_agent_refuses_missing_commit(setup):
    factory, hub, ws, body, root, _ = setup
    await submit(factory, body)
    dispatch = AgentEnvelope.model_validate(ws.messages[0])
    dispatch.payload["worker_source"]["commit"] = "f" * 40
    agent = AgentService(AgentSettings())
    agent.projects = {"p": ProjectRegistration(project_id="p", name="P", path=str(root))}
    runner = agent.runners._runners["codex"]
    runner.run_task = AsyncMock()
    agent_ws = Socket()
    await agent._handle_dispatch(agent_ws, dispatch)
    runner.run_task.assert_not_awaited()
    assert agent_ws.messages[-1]["payload"]["error"] == "worker_source_verification_failed"


@pytest.mark.asyncio
async def test_git_observed_twice_via_worker_transport(setup, tmp_path, monkeypatch):
    """Real immutable Git blobs, Worker HTTP client, real Gateway intake."""
    factory, hub, ws, body, root, _ = setup
    control = tmp_path / "control"
    control.mkdir()
    git(control, "init", "-q", "-b", "codexbridge-control")
    git(control, "config", "user.name", "Test")
    git(control, "config", "user.email", "test@example.com")
    path = control / ".codexbridge/requests/r.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(body.envelope))
    git(control, "add", ".")
    git(control, "commit", "-qm", "request")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import worker_watch
    monkeypatch.setenv("CODEXBRIDGE_GIT_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{control.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "git@github.com:" + REPO + ".git")
    loop = asyncio.get_running_loop()

    class Response:
        status = 202
        def __init__(self, result): self.result = result
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self, _): return json.dumps(self.result).encode()

    def forward(request, timeout):
        assert request.full_url == "https://gateway.example/control/worker-intake/requests"
        receipt = asyncio.run_coroutine_threadsafe(
            submit(factory, IntakeRequest.model_validate_json(request.data),
                   request.get_header("X-worker-token")), loop).result(timeout=10)
        return Response(receipt)

    monkeypatch.setattr(worker_watch, "urlopen", forward)

    def observe_and_forward():
        observation, blobs = worker_watch.git_ssh_control(REPO, "codexbridge-control", "p")
        entry = observation["requests"][0]
        return worker_watch.gateway_intake("https://gateway.example", TOKEN, observation, blobs[entry["sha"]])

    first = await asyncio.to_thread(observe_and_forward)
    replay = await asyncio.to_thread(observe_and_forward)
    assert first["taskId"] == replay["taskId"]
    assert first["created"] is True and replay["created"] is False
    assert await count(factory, TaskModel) == 1
    assert len(ws.messages) == 1
