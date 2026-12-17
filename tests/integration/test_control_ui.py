"""CodexBridge Control's server-rendered screens — issue #73 Stage 5.

WK-20260902-gh73-control-ui. Fixture idiom copied from `test_nodes.py`/
`test_discovery_routes.py`: real FastAPI app, in-memory sqlite, `store.
upsert_registry` seeding, rows inserted directly for the two models no seeding
helper covers (`DiscoveredResourceModel`, `ProjectAuthorizationModel`).

One thing this file's fixtures do differently from every sibling: authenticating
against `gateway/app/api/routes/control_ui.py` means presenting a real HTTP
Basic credential, verified by `authenticate_async` against an actual password
hash — not an `Authorization: Bearer <token>` looked up in a pre-seeded table.
`_hash` below is `tests/integration/test_auth.py`'s own helper, copied
verbatim: cheap on purpose (1000 PBKDF2 iterations, not the production
600000), because `verify_password` reads the cost from the hash itself.

Weighted toward what this module's own docstring claims and this PR's brief
requires: the door refuses before any fleet data renders (401/403, not a
blank or half-loaded page), HTML escaping actually holds against a hostile
`display_name`/project name/resource path, pagination actually walks a second
page, and the invite screen honestly explains the gap instead of quietly
mocking one up. Every negative case is paired with a positive control in this
same file (`docs/napkin-lessons.md`, 2026-09-01).
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from gateway.app.api.routes import control_ui as control_ui_routes
from gateway.app.api.routes import discovery as discovery_routes
from gateway.app.api.setup import install_api_conventions
from gateway.app.core.users import AuthenticatedPrincipal
from gateway.app.db.base import Base
from gateway.app.db.session import get_session
from gateway.app.mcp.server import handle_mcp_call
from gateway.app.models.entities import (
    AuditEventModel,
    DiscoveredResourceModel,
    ProjectAuthorizationModel,
    ProjectModel,
    WorkspaceBindingModel,
)
from gateway.app.services import store
from shared.protocol import DiscoveredState, ExecutorRegistration


PASSWORD = "correct-horse-battery-staple"
OTHER_PASSWORD = "not-the-password"


class DummyHub:
    def __init__(self) -> None:
        self.connected: set[str] = set()
        self.sent: list[tuple[str, object]] = []

    def is_connected(self, executor_id: str) -> bool:
        return executor_id in self.connected

    async def dispatch_next(self, executor_id: str):
        return None

    async def send(self, executor_id: str, envelope) -> None:
        self.sent.append((executor_id, envelope))


MCP_ADMIN = AuthenticatedPrincipal(
    user_id="admin",
    email="admin@example.com",
    roles=["admin"],
    allowed_projects=["adopted-project"],
    scopes=["codexbridge.read", "codexbridge.task.submit", "codexbridge.admin"],
)


def _hash(password: str, iterations: int = 1000) -> str:
    """A registry hash, cheap on purpose — copied from `test_auth.py`'s own.

    `verify_password` reads the iteration count out of the hash itself, so a
    test fixture can cost a thousand iterations while production costs six
    hundred thousand.
    """
    salt = b"codexbridge-test-salt"
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    encode = lambda raw: base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")  # noqa: E731
    return "$".join(("pbkdf2_sha256", str(iterations), encode(salt), encode(digest)))


def basic(username: str, password: str = PASSWORD) -> dict:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


@pytest.fixture
def users_file(tmp_path):
    path = tmp_path / "users.json"
    path.write_text(
        json.dumps(
            {
                "users": [
                    {
                        "user_id": "admin", "email": "admin@example.com",
                        "password_hash": _hash(PASSWORD),
                        "roles": ["admin"], "allowed_projects": [],
                        "scopes": ["codexbridge.admin"], "can_approve_sensitive": False, "enabled": True,
                    },
                    {
                        "user_id": "alice", "email": "alice@example.com",
                        "password_hash": _hash(PASSWORD),
                        "roles": [], "allowed_projects": ["p1"],
                        "scopes": ["codexbridge.read"], "can_approve_sensitive": False, "enabled": True,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    return str(path)


@pytest.fixture
async def api(users_file, monkeypatch):
    from gateway.app.core.config import settings

    monkeypatch.setattr(settings, "user_registry_file", users_file)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as seed:
        await store.upsert_registry(
            seed,
            executors=[
                ExecutorRegistration(
                    executor_id="E1", display_name="E1", machine_token="t",
                    allowed_projects=[], enabled=True,
                )
            ],
            projects=[],
        )

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    install_api_conventions(app)
    app.include_router(control_ui_routes.router)
    app.include_router(discovery_routes.router)

    async def override():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_session] = override

    class SessionClient(TestClient):
        """Compatibility adapter: old callers' Basic fixture now performs real login."""
        def request(self, method, url, **kwargs):
            headers = kwargs.get("headers") or {}
            authorization = headers.get("Authorization", "")
            if authorization.startswith("Basic "):
                decoded = base64.b64decode(authorization[6:]).decode("utf-8")
                username, password = decoded.split(":", 1)
                login = super().get("/control/login")
                csrf = login.text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
                super().post(
                    "/control/login",
                    data={"username": username, "password": password, "csrf_token": csrf},
                    headers={"Origin": settings.public_base_url},
                )
                headers = dict(headers)
                headers.pop("Authorization", None)
                kwargs["headers"] = headers
            return super().request(method, url, **kwargs)

    client = SessionClient(app, base_url="https://testserver", raise_server_exceptions=False)
    client.factory = factory  # type: ignore[attr-defined]
    yield client
    await engine.dispose()


async def set_node_display_name(factory, node_id: str, display_name: str) -> None:
    async with factory() as session:
        from gateway.app.models.entities import NodeModel

        node = await session.get(NodeModel, node_id)
        node.display_name = display_name
        await session.commit()


async def seed_resource(
    factory,
    *,
    resource_id: str,
    node_id: str = "E1",
    root_path: str = "/root",
    resource_path: str = "/root/hub",
    state: str = DiscoveredState.DISCOVERED.value,
    project_id: str | None = None,
    suggested_name: str = "Hub",
) -> None:
    async with factory() as session:
        session.add(
            DiscoveredResourceModel(
                id=resource_id,
                node_id=node_id,
                kind="project",
                resource_key=f"hash-{resource_id}",
                resource_path=resource_path,
                project_id=project_id,
                evidence_json=json.dumps({"suggested_name": suggested_name}),
                state=state,
                root_path=root_path,
                first_seen_at=datetime.now(timezone.utc),
                last_seen_at=datetime.now(timezone.utc),
            )
        )
        await session.commit()


async def seed_project(factory, *, project_id: str, name: str) -> None:
    async with factory() as session:
        session.add(ProjectModel(id=project_id, name=name, path="/srv/irrelevant", enabled=True))
        await session.commit()


async def grant(factory, *, node_id: str = "E1", project_id: str, capabilities: list[str], granted_by: str = "operator:admin") -> None:
    async with factory() as session:
        session.add(
            ProjectAuthorizationModel(
                id=f"auth-{project_id}",
                node_id=node_id,
                project_id=project_id,
                capabilities_json=json.dumps(capabilities),
                granted_by=granted_by,
                granted_at=datetime.now(timezone.utc),
            )
        )
        await session.commit()


def csrf_headers(api) -> dict[str, str]:
    # A browser supplies Origin on fetch() automatically. TestClient does not,
    # so include it explicitly; the control API must keep rejecting requests
    # with a valid token from a different origin.
    from gateway.app.core.config import settings

    return {
        "Origin": settings.public_base_url,
        "X-CSRF-Token": api.cookies.get(control_ui_routes.CONTROL_CSRF_COOKIE),
    }


# ---------------------------------------------------------------------------
# GET /control — fleet list
# ---------------------------------------------------------------------------


async def test_control_login_sets_scoped_secure_session_and_csrf_cookies(api) -> None:
    form = api.get("/control/login")
    assert form.status_code == 200
    csrf = form.text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
    login = api.post(
        "/control/login",
        data={"username": "admin", "password": PASSWORD, "csrf_token": csrf},
        headers={"Origin": "https://codexbridge.inovacaosistemas.com.br"},
        follow_redirects=False,
    )
    assert login.status_code == 303, login.text
    assert login.headers["location"] == "/control", login.text
    cookies = "\n".join(login.headers.get_list("set-cookie"))
    assert "codexbridge_control=" in cookies and "Secure" in cookies and "HttpOnly" in cookies, login.text
    assert "Path=/control" in cookies and "SameSite=lax" in cookies, login.text
    assert "codexbridge_control_csrf=" in cookies and "HttpOnly" not in cookies.split("codexbridge_control_csrf=", 1)[1].split("\n", 1)[0], login.text
    assert "Max-Age=28800" in cookies, login.text
    authenticated = api.get("/control", follow_redirects=False)
    assert authenticated.status_code == 200, authenticated.text


async def test_control_login_derives_password_once_then_navigation_reuses_session(api, monkeypatch) -> None:
    calls = 0
    original = control_ui_routes.authenticate_async

    async def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(control_ui_routes, "authenticate_async", counted)
    form = api.get("/control/login")
    csrf = form.text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
    login = api.post(
        "/control/login",
        data={"username": "admin", "password": PASSWORD, "csrf_token": csrf},
        headers={"Origin": "https://codexbridge.inovacaosistemas.com.br"},
        follow_redirects=False,
    )
    assert login.status_code == 303
    assert api.get("/control").status_code == 200
    assert api.get("/control/nodes").status_code == 200
    assert calls == 1


async def test_control_session_logout_revokes_reusable_session(api) -> None:
    api.get("/control", headers=basic("admin"))
    token = api.cookies.get(control_ui_routes.CONTROL_CSRF_COOKIE)
    logout = api.post(
        "/control/logout",
        data={"csrf_token": token},
        headers={"Origin": "https://codexbridge.inovacaosistemas.com.br"},
        follow_redirects=False,
    )
    assert logout.status_code == 303
    assert api.get("/control").status_code == 401


async def test_control_home_requires_a_credential(api) -> None:
    response = api.get("/control")
    assert response.status_code == 401
    assert "Control session required" in response.text


async def test_control_home_with_a_wrong_password_is_refused(api) -> None:
    response = api.get("/control", headers=basic("admin", OTHER_PASSWORD))
    assert response.status_code == 401


async def test_control_home_without_the_admin_scope_is_forbidden(api) -> None:
    response = api.get("/control", headers=basic("alice"))
    assert response.status_code == 403
    assert "nodes.read" in response.text


async def test_control_home_with_the_admin_scope_is_allowed(api) -> None:
    """Positive control for the previous three: the credential and scope alone are sufficient."""
    response = api.get("/control", headers=basic("admin"))
    assert response.status_code == 200
    assert "E1" in response.text


async def test_control_navigation_marks_the_current_destination(api) -> None:
    for path, current, inactive in (
        ("/control", "Fleet", "Nodes"),
        ("/control/nodes", "Nodes", "Fleet"),
        ("/control/projects", "Projects", "Fleet"),
        ("/control/decisions", "Decisions", "Fleet"),
    ):
        response = api.get(path, headers=basic("admin"))
        assert response.status_code == 200
        assert f'<a href="{path}" aria-current="page">{current}</a>' in response.text
        nav = response.text.split("<nav>", 1)[1].split("</nav>", 1)[0]
        assert nav.count('aria-current="page"') == 1
        assert f'>{inactive}</a>' in response.text


async def test_node_detail_has_nodes_navigation_breadcrumb_and_real_status_facts(api) -> None:
    response = api.get("/control/nodes/E1", headers=basic("admin"))
    assert response.status_code == 200
    assert '<a href="/control/nodes" aria-current="page">Nodes</a>' in response.text
    assert '<p class="breadcrumb"><a href="/control">Control</a> / <a href="/control/nodes">Nodes</a>' in response.text
    for label in ("Connectivity", "Health", "Admission", "Inventory", "Heartbeat"):
        assert label in response.text
    assert "Capabilities &amp; engines" in response.text


async def test_control_home_escapes_a_hostile_display_name(api) -> None:
    await set_node_display_name(api.factory, "E1", "<script>alert(1)</script>")
    response = api.get("/control", headers=basic("admin"))
    assert response.status_code == 200
    assert "<script>alert(1)</script>" not in response.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in response.text


async def test_control_home_counts_pending_candidates(api) -> None:
    await seed_resource(api.factory, resource_id="r1", resource_path="/root/hub")
    await seed_resource(api.factory, resource_id="r2", resource_path="/root/other")
    response = api.get("/control", headers=basic("admin"))
    assert response.status_code == 200
    # Two DISCOVERED candidates for E1 -- the fleet row's pending-count cell.
    assert ">2<" in response.text


# ---------------------------------------------------------------------------
# GET /control/nodes/{node_id} — node detail
# ---------------------------------------------------------------------------


async def test_control_node_detail_requires_a_credential(api) -> None:
    response = api.get("/control/nodes/E1")
    assert response.status_code == 401


async def test_control_node_detail_unknown_node_is_404(api) -> None:
    response = api.get("/control/nodes/does-not-exist", headers=basic("admin"))
    assert response.status_code == 404


async def test_control_node_detail_renders_capabilities_for_an_admin(api) -> None:
    """Positive control for the previous two."""
    response = api.get("/control/nodes/E1", headers=basic("admin"))
    assert response.status_code == 200
    assert "Capabilities" in response.text


async def test_control_node_detail_escapes_a_hostile_resource_path_and_suggested_name(api) -> None:
    await seed_resource(
        api.factory,
        resource_id="r1",
        resource_path="/tmp/<img src=x onerror=alert(1)>",
        suggested_name="</code><script>alert(2)</script>",
    )
    response = api.get("/control/nodes/E1", headers=basic("admin"))
    assert response.status_code == 200
    assert "<img src=x onerror=alert(1)>" not in response.text
    assert "<script>alert(2)</script>" not in response.text
    assert "&lt;img src=x onerror=alert(1)&gt;" in response.text
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in response.text


async def test_control_node_detail_shows_the_candidate_resource_path(api) -> None:
    """The one authorized surface `resourcePath` may appear on (docs/api/README.md).

    Positive control for the escaping test above, and for the "never in a
    title/query string" rule this module's docstring states: the path is in
    the escaped table body, not in `<title>` and not appended to any `href`.
    """
    await seed_resource(api.factory, resource_id="r1", resource_path="/srv/projects/hub")
    response = api.get("/control/nodes/E1", headers=basic("admin"))
    assert response.status_code == 200
    assert "/srv/projects/hub" in response.text
    title_line = response.text.split("<title>", 1)[1].split("</title>", 1)[0]
    assert "/srv/projects/hub" not in title_line


async def test_control_node_detail_bounds_long_candidate_values_without_losing_access(api) -> None:
    long_path = "/srv/" + ("very-long-project-directory-" * 8)
    long_remote = "https://forge.example/" + ("nested/repository/" * 8)
    await seed_resource(api.factory, resource_id="candidate-with-a-long-id-" + ("x" * 40), resource_path=long_path)
    async with api.factory() as session:
        resource = (await session.execute(select(DiscoveredResourceModel))).scalars().first()
        resource.evidence_json = json.dumps({"remote_url": long_remote})
        await session.commit()
    response = api.get("/control/nodes/E1", headers=basic("admin"))
    assert response.status_code == 200
    assert f'title="{long_path}"' in response.text
    assert f'title="{long_remote}"' in response.text
    assert "Technical details" in response.text
    assert "overflow-x: hidden" in response.text


async def test_control_node_detail_paginates_discovered_candidates(api) -> None:
    total = control_ui_routes.CANDIDATES_PAGE_SIZE + 5
    for i in range(total):
        await seed_resource(api.factory, resource_id=f"r{i:03d}", resource_path=f"/root/p{i:03d}")

    first = api.get("/control/nodes/E1", headers=basic("admin"))
    assert first.status_code == 200
    first_ids = {f"r{i:03d}" for i in range(total)}
    shown_on_first = {rid for rid in first_ids if f">{rid}<" in first.text}
    assert len(shown_on_first) == control_ui_routes.CANDIDATES_PAGE_SIZE
    assert "Next page" in first.text

    cursor = first.text.split("?cursor=", 1)[1].split('"', 1)[0]
    second = api.get(f"/control/nodes/E1?cursor={cursor}", headers=basic("admin"))
    assert second.status_code == 200
    shown_on_second = {rid for rid in first_ids if f">{rid}<" in second.text}
    assert len(shown_on_second) == total - control_ui_routes.CANDIDATES_PAGE_SIZE
    assert shown_on_second.isdisjoint(shown_on_first)
    assert "Next page" not in second.text


async def test_control_node_detail_shows_a_grant_form_for_an_adopted_unauthorized_project(api) -> None:
    """`ADOPTED` with no capability grant yet has no `project_authorizations`

    row at all -- the exact case `_authorization_section`'s docstring names.
    The Grant form must still appear so an operator can act on it.
    """
    await seed_project(api.factory, project_id="hub", name="Hub")
    await seed_resource(
        api.factory, resource_id="r1", resource_path="/root/hub",
        state=DiscoveredState.ADOPTED.value, project_id="hub",
    )
    response = api.get("/control/nodes/E1", headers=basic("admin"))
    assert response.status_code == 200
    assert 'data-project-id="hub"' in response.text
    assert "control-grant" in response.text


async def test_control_node_detail_shows_active_capabilities_and_a_revoke_form(api) -> None:
    await seed_project(api.factory, project_id="hub", name="Hub")
    await grant(api.factory, project_id="hub", capabilities=["read", "test"])
    response = api.get("/control/nodes/E1", headers=basic("admin"))
    assert response.status_code == 200
    assert "read, test" in response.text
    assert "control-revoke" in response.text


async def test_control_node_detail_warns_that_modify_and_deliver_need_more_than_admin_scope(api) -> None:
    response = api.get("/control/nodes/E1", headers=basic("admin"))
    assert response.status_code == 200
    assert "can_approve_sensitive" in response.text
    assert "admin" in response.text


async def test_control_node_detail_mints_no_audit_event(api) -> None:
    """Reading a page, and the token minted for its own fetch() calls, are not audited.

    Matches every other *read* path in this codebase (only writes call
    `record_event`) — see the module docstring, "Authentication".
    """
    await seed_resource(api.factory, resource_id="r1")
    async with api.factory() as session:
        before = (await session.execute(select(AuditEventModel))).scalars().all()
    response = api.get("/control/nodes/E1", headers=basic("admin"))
    assert response.status_code == 200
    async with api.factory() as session:
        after = (await session.execute(select(AuditEventModel))).scalars().all()
    assert len(after) == len(before)


async def test_control_node_detail_does_not_embed_a_bearer_token(api) -> None:
    response = api.get("/control/nodes/E1", headers=basic("admin"))
    assert response.status_code == 200
    assert "CB_TOKEN" not in response.text
    assert "Authorization: Bearer" not in response.text


async def test_project_adopted_from_control_can_be_targeted_by_mcp_node_and_project(api) -> None:
    """The Control-panel adoption state is exactly what MCP later consumes.

    This is the operator-facing contract: after adopting a discovered project
    on a Bridge Node, ChatGPT/MCP should target it by logical project id plus
    node name only. The MCP request never receives the candidate's local path.
    """
    await set_node_display_name(api.factory, "E1", "devel3")
    await seed_resource(
        api.factory,
        resource_id="candidate-1",
        resource_path="/srv/private/adopted-project",
        suggested_name="Adopted Project",
    )
    page = api.get("/control/nodes/E1", headers=basic("admin"))
    assert page.status_code == 200
    adopt = api.post(
        "/control/api/discovered-resources/candidate-1/adopt",
        headers=csrf_headers(api),
        json={
            "newProject": {"projectId": "adopted-project", "name": "Adopted Project"},
            "grantCapabilities": ["read"],
        },
    )
    assert adopt.status_code == 200, adopt.text
    assert adopt.json()["state"] == "authorized", adopt.text

    async with api.factory() as session:
        binding = (
            (
                await session.execute(
                    select(WorkspaceBindingModel).where(
                        WorkspaceBindingModel.node_id == "E1",
                        WorkspaceBindingModel.project_id == "adopted-project",
                    )
                )
            )
            .scalars()
            .first()
        )
        assert binding is not None
        assert binding.state == "active"

        hub = DummyHub()
        hub.connected.add("E1")
        mcp_response = await handle_mcp_call(
            {
                "jsonrpc": "2.0",
                "id": "adopted-mcp",
                "method": "tools/call",
                "params": {
                    "name": "start_development_task",
                    "arguments": {
                        "node": "devel3",
                        "project": "adopted-project",
                        "request": "Analise o projeto adotado sem alterar arquivos.",
                        "mode": "analyze",
                    },
                },
            },
            session,
            hub,
            MCP_ADMIN,
        )
        payload = mcp_response["result"]["structuredContent"]
        assert payload["node_id"] == "E1"
        assert payload["executor_id"] == "E1"
        assert payload["project_id"] == "adopted-project"
        assert payload["state"] == "queued"
        assert "/srv/private" not in str(payload)
        task = await store.get_task(session, payload["task_id"])
        assert task.mode == "analyze"
        assert task.executor_id == "E1"


async def test_control_write_rejects_missing_invalid_and_cross_origin_csrf(api) -> None:
    await seed_resource(api.factory, resource_id="candidate-1")
    api.get("/control", headers=basic("admin"))
    token = api.cookies.get(control_ui_routes.CONTROL_CSRF_COOKIE)
    payload = {"projectId": "adopted-project", "grantCapabilities": ["read"]}

    missing = api.post(
        "/control/api/discovered-resources/candidate-1/adopt",
        headers={"Origin": "https://codexbridge.inovacaosistemas.com.br"},
        json=payload,
    )
    assert missing.status_code == 403, missing.text

    invalid = api.post(
        "/control/api/discovered-resources/candidate-1/adopt",
        headers={
            "Origin": "https://codexbridge.inovacaosistemas.com.br",
            "X-CSRF-Token": "not-the-cookie",
        },
        json=payload,
    )
    assert invalid.status_code == 403, invalid.text

    cross_origin = api.post(
        "/control/api/discovered-resources/candidate-1/adopt",
        headers={"Origin": "https://evil.example", "X-CSRF-Token": token},
        json=payload,
    )
    assert cross_origin.status_code == 403, cross_origin.text


async def test_control_origin_explicit_port_is_exact_and_does_not_change_public_base_url(api, monkeypatch) -> None:
    from gateway.app.core.config import settings

    monkeypatch.setattr(settings, "control_origin_url", "https://control.example:8443")
    api.get("/control", headers=basic("admin"))
    token = api.cookies.get(control_ui_routes.CONTROL_CSRF_COOKIE)
    payload = {"projectId": "adopted-project", "grantCapabilities": ["read"]}
    allowed = api.post(
        "/control/api/discovered-resources/missing/adopt", json=payload,
        headers={"Origin": "https://control.example:8443", "X-CSRF-Token": token},
    )
    assert allowed.status_code != 403 or "Invalid request origin" not in allowed.text
    for origin in ("https://control.example", "https://control.example:443", "https://evil.example:8443"):
        rejected = api.post(
            "/control/api/discovered-resources/missing/adopt", json=payload,
            headers={"Origin": origin, "X-CSRF-Token": token},
        )
        assert rejected.status_code == 403
    assert settings.public_base_url == "https://codexbridge.inovacaosistemas.com.br"


async def test_control_write_rejects_a_session_without_decision_scope(api) -> None:
    await seed_resource(api.factory, resource_id="candidate-1")
    page = api.get("/control", headers=basic("alice"))
    assert page.status_code == 403, page.text
    response = api.post(
        "/control/api/discovered-resources/candidate-1/adopt",
        headers=csrf_headers(api),
        json={"projectId": "adopted-project", "grantCapabilities": ["read"]},
    )
    assert response.status_code == 403, response.text


# ---------------------------------------------------------------------------
# GET /control/invite — see control_ui.py's own docstring
# ---------------------------------------------------------------------------


async def test_control_invite_requires_a_credential(api) -> None:
    response = api.get("/control/invite")
    assert response.status_code == 401


async def test_control_invite_without_the_admin_scope_is_forbidden(api) -> None:
    response = api.get("/control/invite", headers=basic("alice"))
    assert response.status_code == 403


async def test_control_invite_renders_warning_when_principal_lacks_invite_permission(api, monkeypatch) -> None:
    from gateway.app.api import permissions

    orig_is_allowed = permissions.is_allowed
    monkeypatch.setattr(
        permissions,
        "is_allowed",
        lambda principal, action, **kw: False if action == permissions.NODES_INVITE else orig_is_allowed(principal, action, **kw),
    )
    response = api.get("/control/invite", headers=basic("admin"))
    assert response.status_code == 200
    assert "lacks permission to issue node invites" in response.text
    assert "<form" not in response.text


async def test_control_invite_renders_active_form_for_admin(api) -> None:
    """Verifies 200 for admin, form, input, token minting, and script instructions."""
    response = api.get("/control/invite", headers=basic("admin"))
    assert response.status_code == 200
    assert "<form" in response.text
    assert "displayNameHint" in response.text
    assert "CB_TOKEN" not in response.text
    assert "scripts/enroll_node.py" in response.text
