"""CodexBridge Control — compact server-rendered administrative navigation.

The persistent shell exposes Fleet, Nodes, Projects and Decisions. Fleet and
node detail retain the discovery/adoption/authorization controls from issue
#73; Projects and Decisions are read from the same stores and DTOs as the JSON
API. Writes remain browser calls to the real `/api/v1/**` contracts, so RBAC,
audit, optimistic concurrency and idempotency are not duplicated in this UI.

## HTML in the gateway's own process, not a second deployable

`gateway/app/main.py:oauth_authorize`/`oauth_authorize_submit` already answer
this question for this codebase: a form is an `HTMLResponse` built from an
f-string with `html.escape` at every interpolation, served from the same
FastAPI app, no template engine dependency. This module follows that
precedent exactly rather than introducing Jinja2 (a new dependency for one
screen) or a second deployable (a build step, a second set of secrets, a
second thing to keep in sync with the JSON contract). When the real Stage 5
SPA arrives, it replaces this shell against the *same* `/api/v1/**` surface —
that is why the shell stays this thin.

## Reads are server-rendered; writes are `fetch()` against the real API

Two different rules for two different things, and conflating them is the
mistake this module is written to avoid:

- **Reads** (the node list, one node's capabilities/engines, a page of
  discovered candidates, the active authorizations on a node) are rendered
  server-side by calling the *exact same* functions the JSON routes call —
  `gateway.app.api.routes.nodes._node_dto`,
  `gateway.app.api.routes.discovery._discovered_resource_dto`,
  `gateway.app.api.routes.authorizations._authorization_dto`, `store.
  list_nodes`/`get_node`/`list_discovered_resources_page`. Nothing here
  recomputes health, capability, or pagination logic — it imports the one
  definition and prints it as HTML instead of JSON. This is also why HTML
  escaping is directly testable with plain `pytest` + `TestClient`, no
  browser needed: the escaped text is in the response body the test already
  reads.
- **Writes** (Adopt, Deny, Grant, Revoke) are `fetch()` calls from inline
  `<script>` against `POST /api/v1/discovered-resources/{id}/adopt|deny` and
  `POST /api/v1/nodes/{nodeId}/projects/{projectId}/authorize|revoke` — the
  brief's own instruction ("as telas chamam os mesmos endpoints JSON que
  C1/C3/C4 já expõem"), and the only way a `403` on granting `modify`/
  `deliver` (`permissions.is_allowed`'s second gate, see
  `docs/control-plane.md` Stage 4) is the *real* one instead of a guess this
  module would have to keep in sync by hand. A write never touches `store.py`
  directly from here.

## Authentication: opaque Control session (replaces the historical Basic design)

The active implementation below uses the login form and the isolated
`control_sessions` store. The old Basic rationale is retained in this
docstring only as historical context; Basic is not parsed by this module.

`current_principal` (`gateway/app/api/auth.py`) reads `Authorization: Bearer
<token>` — and a plain browser navigation (typing the URL, clicking a link)
cannot attach a custom header. Gating `GET /control` on that exact dependency
the way `/api/v1/nodes` is gated would make the page unreachable by a normal
browser, which cannot be "the panel the operator opens on `frida`" — so this
had to be something else, and the brief allows exactly the honest fallback:
"se a única forma honesta hoje for exigir um token colado, diga isso em vez
de inventar sessão de cookie nova."

What is used instead is **HTTP Basic**, verified on *every* request by the
same `gateway.app.core.users.authenticate_async` that
`oauth_authorize_submit` and `POST /api/v1/auth/sign-in` already call — the
identical constant-cost, enumeration-safe password check, not a second one.
Basic is the one standard HTTP credential a browser resends automatically on
every subsequent request to this origin (plain link clicks, pagination,
reloads) without any server-side session state, any cookie, or any token
embedded in a URL or a hidden form field. It needs no CSRF defence — unlike a
cookie session, nothing rides along on a *forged* cross-origin request,
because the browser only ever attaches Basic credentials to requests to the
realm it cached them against, which this deployment's operator establishes by
typing a password into the browser's own native prompt (triggered by this
module's `401` + `WWW-Authenticate: Basic`), never into a form this module
renders. That is the whole reason a cookie session was rejected here: it
would have been a *second* credential mechanism, with its own expiry and its
own forgery surface, to keep correct forever next to the one the JSON surface
already has — the exact shape `docs/napkin-lessons.md` keeps warning about.

Every route in this module is therefore gated by `_control_principal`, which:

1. parses `Authorization: Basic base64(user:pass)`, challenging with `401` +
   `WWW-Authenticate` when it is absent or malformed — the browser's native
   dialog, no HTML form of this module's own;
2. calls `authenticate_async` against it — `401` again on a wrong password,
   with the same opaque message every failed credential gets elsewhere on
   this codebase;
3. derives an `AuthenticatedPrincipal` from the resulting `GatewayUser` —
   same shape `current_principal`/`oauth_authorize_submit` build, `auth_
   scheme="basic"` so it is distinguishable if it ever needs to be;
4. calls `permissions.is_allowed(principal, action)` — the *same* catalogue
   `require_action` enforces on `/api/v1/**` — and refuses with an explicit
   `403` naming the action, never a silent redirect or a blank page. This is
   what "uma tela que recusa na porta" means in practice here: the refusal
   happens before a single row of fleet data is read, not after a `fetch()`
   already reached the browser and failed.

Cost: `authenticate_async` is ~200-600ms of deliberate PBKDF2, and Basic
re-supplies it on *every* click, including "next page". That is the price of
"no server-side session state at all" and is judged acceptable for a
single-operator admin console; `gateway/app/main.py`'s rate limiter is
applied to this whole router in `gateway/app/main.py` (same bucket rule as
`POST /oauth/authorize`) precisely because that repeated derivation is also
the cheapest lever a guesser has against this surface.

**One thing Basic does *not* solve**: the write actions still need a
`Authorization: Bearer` token, because that is the only scheme `/api/v1/**`
accepts and this PR is not the place to teach it a second one (out of scope,
and the mobile/ChatGPT clients depend on Bearer meaning exactly what it means
today). So `GET /control/nodes/{nodeId}` — the one screen with buttons that
write — mints one ordinary, short-lived OAuth access token per render, via
the *same* `store.create_oauth_access_token` call `POST /api/v1/auth/sign-in`
uses, scoped the same way (`principal.scopes ∩ settings.oauth_scopes()`),
landing in the *same* `oauth_access_tokens` table `current_principal` reads.
It is embedded once, inline, in a `<script>` tag for this page's own
`fetch()` calls — never in a URL, a query string, a log line, or
`audit_events` (minting it calls no `record_event`, matching every other
*read* path in this codebase, which is audited by nothing; only the writes
this token goes on to make are audited, by the routes it calls). A fresh page
load mints a fresh token; nothing here reuses or persists one.

## `resourcePath`/`rootPath`: displayed, never leaked sideways

`docs/api/README.md` ("Fields that must never ship") and `docs/control-
plane.md` ("resource_key é dado sensível") name exactly one standing
exception for a server filesystem path: the administrative discovery surface
— `GET /api/v1/nodes/{nodeId}/discovered-resources` and the `adopt`/`deny`
responses. This module's node-detail screen is that same authorized surface,
rendered as HTML instead of JSON, so the path *may* appear in the escaped
table body an operator with `nodes.discoveries.read` is looking at. It must
not appear anywhere else this module writes: never in a `<title>`, never in a
query string (pagination here cursors on the resource's opaque `id`, exactly
like `routes/discovery.py`'s own cursor, never on the path), and this module
calls no logger at any level — there is nothing for it to leak into.

## `/control/invite`: node enrollment invite

`GET /control/invite` connects to `POST /api/v1/nodes/invite` (Issue #76 minimal cut).
Operators with `nodes.invite` can generate a single-use node enrollment token with an
optional display name hint. The screen renders a ready-to-copy `scripts/enroll_node.py`
command that calls `POST /api/v1/nodes/enroll` from the node host to complete enrollment
and save the minted `machine_token` locally.
"""

from __future__ import annotations

import html
import hmac
import json
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.app.api import pagination, permissions
from gateway.app.api.errors import ApiError
from gateway.app.api.permissions import Action
from gateway.app.api.routes.authorizations import _authorization_dto
from gateway.app.api.routes import authorizations as authorizations_routes
from gateway.app.api.routes.decisions import _decision_dto
from gateway.app.api.routes import discovery as discovery_routes
from gateway.app.api.routes import enrollment as enrollment_routes
from gateway.app.api.routes import decisions as decisions_routes
from gateway.app.api.routes.discovery import _discovered_resource_dto
from gateway.app.api.routes.nodes import _node_dto
from gateway.app.api.routes.projects import _batch_status_fields
from gateway.app.api.routes.decisions import _decision_public_id
from gateway.app.api import concurrency
from gateway.app.core.config import settings
from gateway.app.core.oauth import generate_access_token
from gateway.app.core.users import AuthenticatedPrincipal, authenticate_async, lookup_user
from gateway.app.api.auth import visible_projects
from gateway.app.db.session import get_session
from gateway.app.services import store
from shared.protocol import Capability


router = APIRouter(prefix="/control")

# The client label recorded on a token this module mints — mirrors `routes/
# auth.py`'s `MOBILE_CLIENT_ID`. Fixed, never taken from the request, for the
# same reason: this is a first-party surface, and a caller-supplied label
# would let a forged caller mislabel its own audit trail.
CONTROL_CLIENT_ID = "codexbridge-control"
CONTROL_SESSION_COOKIE = "codexbridge_control"
CONTROL_CSRF_COOKIE = "codexbridge_control_csrf"

# Rows per HTML page of discovered candidates. Smaller than `pagination.
# DEFAULT_LIMIT` (50) on purpose -- an operator reading a table, not a client
# paging through JSON, and `docs/control-plane.md` cites 247 real candidates
# from one scan, so this list is worth keeping short per screen.
CANDIDATES_PAGE_SIZE = 20


# ---------------------------------------------------------------------------
# Authentication and authorization -- see the module docstring for the design
# ---------------------------------------------------------------------------


def _csrf_origin_is_same_origin(request: Request) -> bool:
    """Accept only the exact, explicitly configured externally visible origin."""
    configured = settings.control_origin_url or settings.public_base_url
    expected = urlsplit(configured)
    if (expected.scheme not in {"http", "https"} or not expected.hostname
            or expected.username is not None or expected.password is not None
            or expected.path not in {"", "/"} or expected.query or expected.fragment):
        return False

    def exact_origin(value: str | None) -> bool:
        if not value:
            return False
        parsed = urlsplit(value)
        if (parsed.scheme != expected.scheme or parsed.hostname != expected.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
            return False
        # urlsplit.port raises on malformed/non-numeric ports. Default ports
        # are normalized only when both sides omit/use the scheme default;
        # an explicitly configured :8443 must match :8443 exactly.
        try:
            return parsed.port == expected.port
        except ValueError:
            return False

    origin = request.headers.get("origin")
    if origin:
        return exact_origin(origin)
    referer = request.headers.get("referer")
    if referer:
        parsed = urlsplit(referer)
        return exact_origin(parsed._replace(path="", query="", fragment="").geturl())
    return False


def _require_csrf(request: Request, supplied: str | None) -> None:
    cookie = request.cookies.get(CONTROL_CSRF_COOKIE)
    if not cookie or not supplied or not hmac.compare_digest(cookie, supplied):
        raise HTTPException(status_code=403, detail="Invalid CSRF token.")
    if not _csrf_origin_is_same_origin(request):
        raise HTTPException(status_code=403, detail="Invalid request origin.")


def _set_csrf_cookie(response: Response, token: str, *, max_age: int = 900) -> None:
    response.set_cookie(
        CONTROL_CSRF_COOKIE, token, secure=True, httponly=False,
        samesite="lax", path="/control", max_age=max_age,
    )


def _set_session_cookie(response: Response, token: str, ttl: int) -> None:
    response.set_cookie(
        CONTROL_SESSION_COOKIE, token, secure=True, httponly=True,
        samesite="lax", path="/control", max_age=ttl,
    )


def _safe_return_to(value: str | None) -> str:
    """Keep login redirects inside the Control origin."""
    if not value:
        return "/control"
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/control"):
        return "/control"
    return parsed.path + (f"?{parsed.query}" if parsed.query else "")


def _login_redirect(request: Request) -> RedirectResponse:
    target = _safe_return_to(request.url.path + (f"?{request.url.query}" if request.url.query else ""))
    return RedirectResponse(
        "/control/login?return_to=" + quote(target, safe="/?:=&"),
        status_code=303,
        headers={"Cache-Control": "no-store"},
    )


async def _control_page_principal(
    request: Request, action: Action, session: AsyncSession,
) -> AuthenticatedPrincipal | RedirectResponse:
    try:
        return await _control_principal(request, action, session)
    except HTTPException as exc:
        if exc.status_code == 401:
            return _login_redirect(request)
        raise


async def _control_principal(
    request: Request, action: Action, session: AsyncSession,
) -> AuthenticatedPrincipal:
    """Resolve, verify and authorize the operator for one `/control` request.

    Raises the `401`/`403` this module's docstring describes; never returns a
    principal that has not cleared `permissions.is_allowed(principal,
    action)`.
    """
    token = request.cookies.get(CONTROL_SESSION_COOKIE)
    now = datetime.now(timezone.utc)
    if not token:
        raise HTTPException(status_code=401, detail="Control session required.")
    item = await store.get_control_session(
        session, token, now=now,
        idle_deadline=now - timedelta(seconds=settings.control_session_idle_ttl_seconds),
    )
    user = lookup_user(settings.user_registry_file, item.user_id) if item else None
    if item is None or user is None or not user.enabled:
        raise HTTPException(status_code=401, detail="Control session required.")
    principal = AuthenticatedPrincipal(
        user_id=user.user_id,
        email=user.email,
        roles=user.roles,
        allowed_projects=user.allowed_projects,
        scopes=user.scopes,
        can_approve_sensitive=user.can_approve_sensitive,
        auth_scheme="control_session",
    )
    if not permissions.is_allowed(principal, action):
        raise HTTPException(
            status_code=403,
            detail=(
                f"Signed in as {user.user_id!r}, but this screen requires the "
                f"{action.name!r} permission (scope {action.scope}). "
                "GET /api/v1/auth/me reports what this account may do."
            ),
        )
    return principal


@router.get("/login", response_class=HTMLResponse)
async def control_login_form(return_to: str | None = Query(default=None)) -> Response:
    csrf = secrets.token_urlsafe(32)
    destination = _safe_return_to(return_to)
    response = HTMLResponse(f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>CodexBridge Control · Sign in</title><style>{_BASE_CSS if "_BASE_CSS" in globals() else ""} body{{min-height:100vh;display:grid;place-items:center}}main{{width:min(28rem,calc(100% - 2rem));background:#fff;padding:2rem;border:1px solid #d9e0e6;border-radius:12px;box-shadow:0 8px 30px #10233118}}label{{display:grid;gap:.3rem;margin:1rem 0}}input{{width:100%}}button{{width:100%;margin-top:.5rem}}</style></head>
<body><main><p class="muted">CodexBridge</p><h1>Control</h1><p class="hint">Sign in to manage the Gateway fleet.</p><form method="post" action="/control/login">
<input type="hidden" name="csrf_token" value="{html.escape(csrf)}"><input type="hidden" name="return_to" value="{html.escape(destination)}">
<label>Username <input name="username" autocomplete="username" required></label>
<label>Password <input type="password" name="password" autocomplete="current-password" required></label>
<button class="primary" type="submit">Sign in</button></form></main></body></html>''', headers={"Cache-Control": "no-store"})
    _set_csrf_cookie(response, csrf)
    return response


@router.post("/login")
async def control_login(
    request: Request, response: Response, username: str = Form(...),
    password: str = Form(...), csrf_token: str = Form(...),
    return_to: str | None = Form(default=None),
    session: AsyncSession = Depends(get_session),
) -> Response:
    _require_csrf(request, csrf_token)
    outcome = await authenticate_async(settings.user_registry_file, username, password)
    if not outcome.ok or outcome.user is None or not outcome.user.enabled:
        raise HTTPException(status_code=401, detail="Invalid username or password.")
    old = request.cookies.get(CONTROL_SESSION_COOKIE)
    now = datetime.now(timezone.utc)
    if old:
        await store.revoke_control_session(session, old, now=now)
    token = generate_access_token()
    await store.create_control_session(
        session, token=token, user_id=outcome.user.user_id, created_at=now,
        expires_at=now + timedelta(seconds=settings.control_session_absolute_ttl_seconds),
    )
    redirect = RedirectResponse(_safe_return_to(return_to), status_code=303, headers={"Cache-Control": "no-store"})
    _set_session_cookie(redirect, token, settings.control_session_absolute_ttl_seconds)
    _set_csrf_cookie(
        redirect, secrets.token_urlsafe(32),
        max_age=settings.control_session_absolute_ttl_seconds,
    )
    return redirect


@router.post("/logout")
async def control_logout(
    request: Request, csrf_token: str | None = Form(default=None),
    session: AsyncSession = Depends(get_session),
) -> Response:
    _require_csrf(request, csrf_token or request.headers.get("X-CSRF-Token"))
    token = request.cookies.get(CONTROL_SESSION_COOKIE)
    if token:
        await store.revoke_control_session(session, token, now=datetime.now(timezone.utc))
    response = RedirectResponse("/control/login", status_code=303, headers={"Cache-Control": "no-store"})
    response.delete_cookie(CONTROL_SESSION_COOKIE, path="/control")
    response.delete_cookie(CONTROL_CSRF_COOKIE, path="/control")
    return response


async def _control_write_principal(
    request: Request, action: Action, csrf_token: str | None, session: AsyncSession,
) -> AuthenticatedPrincipal:
    _require_csrf(request, csrf_token)
    return await _control_principal(request, action, session)


@router.post("/api/discovered-resources/{resource_id}/adopt")
async def control_adopt(
    resource_id: str, payload: discovery_routes.AdoptDiscoveredResourceRequest,
    request: Request, response: Response,
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    principal = await _control_write_principal(
        request, permissions.NODES_DISCOVERIES_DECIDE, csrf_token, session
    )
    return await discovery_routes.adopt_discovered_resource(
        resource_id, payload, response, idempotency_key, principal, session
    )


@router.post("/api/discovered-resources/{resource_id}/deny")
async def control_deny(
    resource_id: str, request: Request, response: Response,
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    principal = await _control_write_principal(
        request, permissions.NODES_DISCOVERIES_DECIDE, csrf_token, session
    )
    return await discovery_routes.deny_discovered_resource(
        resource_id, response, idempotency_key, principal, session
    )


@router.post("/api/nodes/{node_id}/projects/{project_id}/authorize")
async def control_authorize(
    node_id: str, project_id: str, payload: authorizations_routes.AuthorizeNodeProjectRequest,
    request: Request,
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    principal = await _control_write_principal(
        request, permissions.NODES_AUTHORIZATIONS_MANAGE, csrf_token, session
    )
    return await authorizations_routes.authorize_node_project(
        node_id, project_id, payload, principal, session
    )


@router.post("/api/nodes/{node_id}/projects/{project_id}/revoke")
async def control_revoke(
    node_id: str, project_id: str, request: Request,
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    principal = await _control_write_principal(
        request, permissions.NODES_AUTHORIZATIONS_MANAGE, csrf_token, session
    )
    return await authorizations_routes.revoke_node_project(
        node_id, project_id, principal, session
    )


@router.post("/api/nodes/invite", status_code=201)
async def control_invite_api(
    body: enrollment_routes.NodeInviteRequest, request: Request,
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    principal = await _control_write_principal(request, permissions.NODES_INVITE, csrf_token, session)
    return await enrollment_routes.invite_node(body, principal, session)


@router.post("/api/decisions/{decision_id}/{outcome}")
async def control_decision_api(
    decision_id: str, outcome: str, body: dict, request: Request, response: Response,
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    principal = await _control_write_principal(request, permissions.DECISIONS_DECIDE, csrf_token, session)
    if outcome == "approve":
        payload = decisions_routes.DecisionApproveRequest.model_validate(body)
        return await decisions_routes.approve_decision(decision_id, payload, response, if_match, idempotency_key, principal, session)
    if outcome == "reject":
        payload = decisions_routes.DecisionRejectRequest.model_validate(body)
        return await decisions_routes.reject_decision(decision_id, payload, response, if_match, idempotency_key, principal, session)
    raise HTTPException(status_code=404, detail="Unknown decision outcome.")


# ---------------------------------------------------------------------------
# Rendering — plain f-strings + html.escape, exactly `oauth_authorize`'s idiom
# ---------------------------------------------------------------------------


def _e(value: object) -> str:
    """`html.escape`, tolerant of None -- the one interpolation function this

    module uses for every value that did not originate as a literal in this
    file. A `display_name`, a `resourcePath`, a `health_reason` are all text
    someone else wrote (an operator, a node's own hostname probe); none of
    them may become markup.
    """
    if value is None:
        return ""
    return html.escape(str(value))


_BASE_CSS = """
:root { color-scheme: light; font: 14px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
        --ink: #17202a; --muted: #65717d; --line: #d9e0e6; --panel: #fff; --accent: #245b8a; --nav: #102331; }
* { box-sizing: border-box; }
html, body { max-width: 100%; overflow-x: hidden; }
body { margin: 0; background: #f4f6f8; color: var(--ink); }
main, header > div { max-width: 76rem; margin: 0 auto; padding: 0 1rem; }
header { background: var(--nav); color: #fff; border-bottom: 3px solid #2f78ad; }
header > div { display: flex; align-items: center; justify-content: space-between; gap: 1rem; min-height: 3.5rem; }
.brand { color: #fff; font-weight: 700; text-decoration: none; letter-spacing: .02em; }
nav { display: flex; gap: .2rem; flex-wrap: wrap; }
nav a { color: #dfeaf3; padding: .55rem .7rem; text-decoration: none; border-radius: 4px; }
nav a:hover, nav a[aria-current="page"] { background: #2f78ad; color: #fff; box-shadow: inset 0 -2px #b9e3ff; }
main { padding-top: 1.2rem; padding-bottom: 2rem; }
h1 { font-size: clamp(1.45rem, 2vw, 2rem); margin: .35rem 0 .25rem; }
h2 { font-size: 1.15rem; margin-top: 2rem; border-bottom: 1px solid #ddd; padding-bottom: .35rem; }
table { border-collapse: collapse; width: 100%; margin: .75rem 0; background: var(--panel); table-layout: fixed; }
th, td { text-align: left; vertical-align: top; padding: .55rem .6rem; border-bottom: 1px solid #eee; font-size: .92rem; overflow-wrap: anywhere; }
th { color: #555; font-weight: 600; }
code { background: #f3f3f3; padding: .1rem .3rem; border-radius: 3px; font-size: .88rem; }
.tag { display: inline-block; padding: .1rem .5rem; border-radius: 999px; font-size: .8rem; }
.tag-ok { background: #dcfce7; color: #166534; }
.tag-degraded { background: #fef9c3; color: #854d0e; }
.tag-offline { background: #fee2e2; color: #991b1b; }
.tag-unknown { background: #e5e7eb; color: #374151; }
.hint { color: #555; font-size: .92rem; }
.error { color: #b91c1c; font-size: .9rem; margin: .25rem 0; }
.notice { background: #eff6ff; border: 1px solid #bfdbfe; padding: .75rem 1rem; border-radius: 6px; }
.warn { background: #fffbeb; border: 1px solid #fde68a; padding: .5rem .75rem; border-radius: 6px; font-size: .88rem; }
form.inline { display: inline; }
fieldset { border: 1px solid #ddd; border-radius: 6px; margin: .5rem 0; }
pre { background: #f3f3f3; padding: .5rem .75rem; border-radius: 4px; overflow-x: auto; font-size: .88rem; }
pre code { background: none; padding: 0; }
.panel { background: var(--panel); border: 1px solid var(--line); border-radius: 10px; padding: .8rem 1rem; margin: .8rem 0; min-width: 0; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(13rem, 1fr)); gap: .7rem; }
.status-grid { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: .6rem; margin: 1rem 0; }
.status-card { background: var(--panel); border: 1px solid var(--line); border-radius: 9px; padding: .7rem .8rem; min-width: 0; }
.status-card .metric { overflow-wrap: anywhere; }
.metric-label { text-transform: uppercase; letter-spacing: .06em; }
.metric { font-size: 1.35rem; font-weight: 700; }
.metric-label { display: block; color: var(--muted); font-size: .72rem; font-weight: 600; }
.muted { color: var(--muted); }
.breadcrumb { color: var(--muted); font-size: .88rem; margin: 0 0 .75rem; }
.breadcrumb a { color: var(--accent); }
.page-header { display: flex; justify-content: space-between; gap: 1rem; align-items: flex-start; }
.page-header > * { min-width: 0; }
.node-tabs { display: flex; gap: .35rem; flex-wrap: wrap; border-bottom: 1px solid var(--line); margin: 1rem 0; }
.node-tabs a { color: var(--accent); padding: .55rem .7rem; text-decoration: none; border-bottom: 3px solid transparent; }
.node-tabs a[aria-current="page"] { color: var(--ink); border-color: var(--accent); font-weight: 700; }
.node-card { display: block; color: inherit; text-decoration: none; transition: box-shadow .15s, transform .15s; }
.node-card:hover, .node-card:focus-visible { box-shadow: 0 4px 16px #10233120; transform: translateY(-1px); outline: 3px solid #b9e3ff; }
dialog { border: 0; border-radius: 10px; box-shadow: 0 12px 45px #10233140; max-width: min(34rem, calc(100% - 2rem)); padding: 1.2rem; }
dialog::backdrop { background: #10233166; }
dialog menu { display: flex; gap: .5rem; justify-content: flex-end; padding: 0; }
.technical { color: var(--muted); font-size: .88rem; overflow-wrap: anywhere; }
.truncate { display: block; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.candidate-table th:nth-child(1) { width: 14%; } .candidate-table th:nth-child(2) { width: 10%; }
.candidate-table th:nth-child(3) { width: 28%; } .candidate-table th:nth-child(4) { width: 34%; }
.technical-block { display: grid; gap: .25rem; min-width: 0; }
.technical-block code { display: block; overflow-wrap: anywhere; word-break: break-word; }
details > summary { cursor: pointer; color: var(--accent); font-weight: 600; }
.action-stack, .control-adopt, .control-grant { display: flex; flex-wrap: wrap; align-items: center; gap: .4rem; }
.action-stack form { display: inline-flex; flex-wrap: wrap; gap: .35rem; align-items: center; }
input, textarea { max-width: 100%; min-width: 0; border: 1px solid #aeb9c3; border-radius: 4px; padding: .38rem .45rem; }
fieldset.capabilities { border: 0; padding: 0; margin: 0; display: flex; flex-wrap: wrap; gap: .25rem .55rem; }
button { border: 1px solid #9daab5; background: #fff; color: var(--ink); border-radius: 4px; padding: .35rem .65rem; cursor: pointer; }
button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
button.danger { color: #a22929; }
button:disabled { cursor: wait; opacity: .55; }
@media (max-width: 900px) { .status-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
@media (max-width: 700px) { header > div { align-items: flex-start; flex-direction: column; padding-top: .7rem; padding-bottom: .5rem; } nav a { padding: .3rem .45rem; } .page-header { flex-direction: column; } .status-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } table { display: block; overflow: visible; white-space: normal; } thead { display: none; } tbody, tr, td { display: block; width: 100%; } tr { border-bottom: 1px solid var(--line); padding: .4rem 0; } td { border: 0; padding: .3rem 0; } td:before { content: attr(data-label); display: block; color: var(--muted); font-size: .72rem; font-weight: 700; text-transform: uppercase; letter-spacing: .04em; } .truncate { white-space: normal; overflow: visible; text-overflow: clip; } }
@media (max-width: 380px) { main, header > div { padding-left: .7rem; padding-right: .7rem; } .status-grid { grid-template-columns: 1fr 1fr; gap: .4rem; } .status-card { padding: .55rem; } }
""".strip()

# The node-detail page's write behaviour: Adopt/Deny/Grant/Revoke, each a
# `fetch()` POST against the real `/api/v1/**` routes C1/C3/C4 already ship
# (see the module docstring, "Reads are server-rendered; writes are
# fetch()"). A plain string, never an f-string: every dynamic value it needs
# (`CB_TOKEN`, `CB_NODE_ID`) is declared as a `const` by the two lines the
# caller prepends via `json.dumps` (JS-literal-safe, unlike Python's `!r` —
# see `_candidate_row`'s docstring on why operator-supplied text is never
# spliced into a JS-call string), and every other dynamic value
# (`resourceId`, `projectId`) is read back from a form's `dataset` — set via
# HTML-escaped `data-*` attributes, never through inline `onsubmit=`.
_CONTROL_JS = """
function reportError(id, err) {
  const el = document.getElementById(id);
  if (el) { el.textContent = err; }
}
async function callApi(path, body) {
  const csrf = document.cookie.match(/(?:^|; )codexbridge_control_csrf=([^;]*)/);
  const resp = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf ? decodeURIComponent(csrf[1]) : "" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await resp.json().catch(function () { return {}; });
  if (!resp.ok) {
    throw new Error((data && data.message) || (resp.status + " " + resp.statusText));
  }
  return data;
}
document.querySelectorAll(".control-adopt").forEach(function (form) {
  form.addEventListener("submit", async function (evt) {
    evt.preventDefault();
    if (form.dataset.busy === "true") return;
    form.dataset.busy = "true"; form.querySelectorAll("button").forEach(function (b) { b.disabled = true; });
    const resourceId = form.dataset.resourceId;
    const caps = Array.from(form.querySelectorAll("input[name=cap]:checked")).map(function (el) { return el.value; });
    const projectId = form.projectId.value.trim();
    const newId = form.newProjectId.value.trim();
    const newName = form.newProjectName.value.trim();
    const body = { grantCapabilities: caps };
    if (projectId) { body.projectId = projectId; }
    else if (newId && newName) { body.newProject = { projectId: newId, name: newName }; }
    else {
      form.dataset.busy = "false"; form.querySelectorAll("button").forEach(function (b) { b.disabled = false; });
      reportError("err-" + resourceId, "Provide an existing projectId or a new project id+name.");
      return;
    }
    try {
      await callApi("/control/api/discovered-resources/" + encodeURIComponent(resourceId) + "/adopt", body);
      location.reload();
    } catch (e) { form.dataset.busy = "false"; form.querySelectorAll("button").forEach(function (b) { b.disabled = false; }); reportError("err-" + resourceId, e.message); }
  });
});
document.querySelectorAll("[data-dialog-target]").forEach(function (button) {
  button.addEventListener("click", function () {
    const dialog = document.getElementById(button.dataset.dialogTarget);
    if (dialog && typeof dialog.showModal === "function") dialog.showModal();
  });
});
document.querySelectorAll("dialog .cancel-dialog").forEach(function (button) {
  button.addEventListener("click", function () { button.closest("dialog").close(); });
});
document.querySelectorAll(".control-deny").forEach(function (form) {
  form.addEventListener("submit", async function (evt) {
    evt.preventDefault();
    if (form.dataset.busy === "true") return;
    form.dataset.busy = "true"; form.querySelectorAll("button").forEach(function (b) { b.disabled = true; });
    const resourceId = form.dataset.resourceId;
    try {
      await callApi("/control/api/discovered-resources/" + encodeURIComponent(resourceId) + "/deny", undefined);
      location.reload();
    } catch (e) { form.dataset.busy = "false"; form.querySelectorAll("button").forEach(function (b) { b.disabled = false; }); reportError("err-" + resourceId, e.message); }
  });
});
document.querySelectorAll(".control-grant").forEach(function (form) {
  form.addEventListener("submit", async function (evt) {
    evt.preventDefault();
    if (form.dataset.busy === "true") return;
    form.dataset.busy = "true"; form.querySelectorAll("button").forEach(function (b) { b.disabled = true; });
    const projectId = form.dataset.projectId;
    const caps = Array.from(form.querySelectorAll("input[name=cap]:checked")).map(function (el) { return el.value; });
    try {
      await callApi(
        "/control/api/nodes/" + encodeURIComponent(CB_NODE_ID) + "/projects/" + encodeURIComponent(projectId) + "/authorize",
        { capabilities: caps }
      );
      location.reload();
    } catch (e) { form.dataset.busy = "false"; form.querySelectorAll("button").forEach(function (b) { b.disabled = false; }); reportError("err-auth-" + projectId, e.message); }
  });
});
document.querySelectorAll(".control-revoke").forEach(function (form) {
  form.addEventListener("submit", async function (evt) {
    evt.preventDefault();
    if (form.dataset.busy === "true" || !window.confirm("Revoke this project authorization?")) return;
    form.dataset.busy = "true"; form.querySelectorAll("button").forEach(function (b) { b.disabled = true; });
    const projectId = form.dataset.projectId;
    try {
      await callApi(
        "/control/api/nodes/" + encodeURIComponent(CB_NODE_ID) + "/projects/" + encodeURIComponent(projectId) + "/revoke",
        undefined
      );
      location.reload();
    } catch (e) { form.dataset.busy = "false"; form.querySelectorAll("button").forEach(function (b) { b.disabled = false; }); reportError("err-auth-" + projectId, e.message); }
  });
});
""".strip()


def _health_tag(health: str) -> str:
    return f'<span class="tag tag-{_e(health)}">{_e(health)}</span>'


def _compact(value: object, *, limit: int = 42) -> str:
    """Keep long operator/node values legible without losing their full value."""
    text = "" if value is None else str(value)
    shown = text if len(text) <= limit else text[: limit - 1] + "…"
    return f'<span class="truncate" title="{_e(text)}">{_e(shown) or "&mdash;"}</span>'


def _status_card(label: str, value: str, detail: object = "") -> str:
    return f'<div class="status-card"><span class="metric-label">{_e(label)}</span><div class="metric">{value}</div><div class="muted">{_e(detail)}</div></div>'


def _node_status_section(dto: dict) -> str:
    health = dto.get("health") or "unknown"
    connectivity = {"ok": "Connected", "degraded": "Connected", "offline": "Offline", "unknown": "Unknown"}.get(health, health)
    inventory = "Stale" if dto.get("inventoryStale") else "Current"
    heartbeat = dto.get("lastSeenAt") or "Never observed"
    return f'''<div class="status-grid">
      {_status_card("Connectivity", _e(connectivity), "derived from real executor liveness")}
      {_status_card("Health", _health_tag(health), dto.get("healthReason") or "No additional reason reported")}
      {_status_card("Admission", _e(dto.get("admissionState") or "unknown"), "node admission state")}
      {_status_card("Inventory", _e(inventory), dto.get("inventoryObservedAt") or "No inventory observation")}
      {_status_card("Heartbeat", _compact(heartbeat, limit=25), "last executor heartbeat")}
    </div>'''


def _capability_checkboxes(*, checked: frozenset[Capability] = frozenset()) -> str:
    """One `<label><input type=checkbox name=cap value=...>...` per `Capability`.

    Reads the vocabulary from `shared.protocol.Capability` — the same
    derived-from-`TaskMode` enum `CAPABILITY_MODES`/`AUTO_AUTHORIZABLE_
    CAPABILITIES` already use — rather than four literal strings copy-pasted
    at each call site, so a fifth capability (should one ever exist) shows up
    here without a second place to remember to edit. Nothing here is
    `disabled`: an operator may always uncheck a suggested default (e.g.
    adopting with no grant at all, leaving a candidate `ADOPTED` but not yet
    `AUTHORIZED` — see `docs/control-plane.md`, "Adoption does not
    automatically grant every operational capability").
    """
    boxes = []
    for capability in Capability:
        attr = " checked" if capability in checked else ""
        label = {"read": "Read", "test": "Test", "modify": "Modify", "deliver": "Deliver"}.get(capability.value, capability.value)
        boxes.append(
            f'<label><input type="checkbox" name="cap" value="{capability.value}"{attr} /> {label} <span class="muted">({capability.value})</span></label>'
        )
    return "\n      ".join(boxes)


def _page(title: str, body: str, *, active: str = "fleet", breadcrumbs: str = "") -> HTMLResponse:
    """The one page skeleton every `/control` route renders through.

    `title` must never carry `resourcePath`/`rootPath` -- see the module
    docstring's "resourcePath/rootPath" section. Every caller in this module
    passes a title built from static strings and, at most, a node's
    `displayName`/id, which are not in that sensitive category.
    """
    nav_items = (("fleet", "/control", "Fleet"), ("nodes", "/control/nodes", "Nodes"),
                 ("projects", "/control/projects", "Projects"), ("decisions", "/control/decisions", "Decisions"))
    nav_links = []
    for key, href, label in nav_items:
        current = ' aria-current="page"' if active == key else ""
        nav_links.append(f'<a href="{href}"{current}>{label}</a>')
    nav = "".join(nav_links)
    return HTMLResponse(
        f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <title>{_e(title)}</title>
    <style>{_BASE_CSS}</style>
  </head>
  <body>
    <header><div><a class="brand" href="/control">CodexBridge Control</a>
      <nav>{nav} <button id="control-logout" type="button">Sign out</button></nav>
    </div></header>
    <main>{breadcrumbs}{body}</main>
""" + '''<script>
document.getElementById("control-logout").addEventListener("click", async function () {
  const match = document.cookie.match(/(?:^|; )''' + CONTROL_CSRF_COOKIE + '''=([^;]*)/);
  if (!match) return;
  const response = await fetch("/control/logout", {method: "POST", headers: {"X-CSRF-Token": decodeURIComponent(match[1])}});
  if (response.redirected) window.location = response.url;
});
</script></body></html>''', headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


# ---------------------------------------------------------------------------
# GET /control — fleet list
# ---------------------------------------------------------------------------


@router.get("", response_class=HTMLResponse)
async def control_home(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    principal = await _control_page_principal(request, permissions.NODES_READ, session)
    if isinstance(principal, RedirectResponse):
        return principal
    rows = await store.list_nodes(session)

    body_rows = []
    for node, executor in rows:
        dto = _node_dto(node, executor)
        pending = await store.count_decidable_discovered_resources(session, node.id)
        admission = "enabled" if dto["enabled"] else "disabled"
        stale_note = ' <span class="hint">(stale)</span>' if dto["inventoryStale"] else ""
        body_rows.append(
            f"""<tr>
  <td colspan="5"><a class="node-card" href="/control/nodes/{_e(node.id)}">
    <strong>{_e(dto['displayName'])}</strong> <span class="muted">{_e(dto['id'])}</span>
    <span>{_health_tag(dto['health'])} · Admission: {_e(admission)} · Inventory: {_e('stale' if dto['inventoryStale'] else 'current')}{stale_note}</span>
    <span class="muted">Pending candidates: {pending if pending else '&mdash;'} · Agent {_e(dto['agentVersion']) or '&mdash;'}</span>
  </a></td>
</tr>"""
        )

    table = (
        "<table><thead><tr><th>Node</th><th>Health</th><th>Admission</th>"
        "<th>Pending candidates</th><th>Executor version</th></tr></thead>"
        f"<tbody>{''.join(body_rows) or '<tr><td colspan=5>No Bridge Nodes registered.</td></tr>'}</tbody></table>"
    )

    body = f"""
    <h1>CodexBridge Control &middot; Fleet</h1>
    <p class="hint">Signed in as {_e(principal.user_id)}. {len(rows)} node(s).</p>
    {table}
    """
    return _page("CodexBridge Control", body, active="fleet")


@router.get("/nodes", response_class=HTMLResponse)
async def control_nodes(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Stable Nodes destination; the fleet remains the compact overview."""
    principal = await _control_page_principal(request, permissions.NODES_READ, session)
    if isinstance(principal, RedirectResponse):
        return principal
    rows = await store.list_nodes(session)
    rendered = []
    for node, executor in rows:
        dto = _node_dto(node, executor)
        rendered.append(
            f"<tr><td><a href=\"/control/nodes/{_e(node.id)}\">{_e(dto['displayName'])}</a>"
            f"<br><span class=\"muted\"><code>{_e(node.id)}</code></span></td>"
            f"<td>{_health_tag(dto['health'])}</td><td>{_e(dto['admissionState'])}</td>"
            f"<td>{'stale' if dto['inventoryStale'] else 'current'}</td>"
            f"<td>{_e(dto['lastSeenAt']) or '&mdash;'}</td></tr>"
        )
    body = f"""<h1>Nodes</h1><p class=\"hint\">{len(rows)} registered node(s). Admission, health, heartbeat and inventory freshness are separate facts.</p>
    <div class=\"panel\"><table><thead><tr><th>Node</th><th>Health</th><th>Admission</th><th>Inventory</th><th>Last heartbeat</th></tr></thead>
    <tbody>{''.join(rendered) or '<tr><td colspan=5>No Bridge Nodes registered.</td></tr>'}</tbody></table></div>"""
    return _page("CodexBridge Control · Nodes", body, active="nodes")


@router.get("/projects", response_class=HTMLResponse)
async def control_projects(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Project dashboard using the same visibility and status calculations as JSON."""
    principal = await _control_page_principal(request, permissions.PROJECTS_READ, session)
    if isinstance(principal, RedirectResponse):
        return principal
    allowed = visible_projects(principal)
    projects = await store.list_projects(session)
    if allowed is not None:
        projects = [project for project in projects if project.id in allowed]
    fields = await _batch_status_fields(session, projects)
    rendered = []
    for project in projects:
        dto = fields[project.id]
        availability = "enabled" if dto["enabled"] else "disabled"
        reason = "healthy" if dto["health"] == "ok" else {
            "degraded": "enabled, but no assigned executor is live",
            "unknown": "enabled, but no executor is assigned",
            "disabled": "disabled by registry",
        }.get(dto["health"], dto["health"])
        rendered.append(f"""<tr><td><strong>{_e(dto['name'])}</strong><br><code>{_e(dto['id'])}</code></td>
        <td>{_e(availability)}</td><td>{_health_tag(dto['health'])}<br><span class=\"muted\">{_e(reason)}</span></td>
        <td>{dto['pendingDecisions']}</td><td>{dto['activeMissions']}</td><td>{dto['totalSessions']}</td></tr>""")
    body = f"""<h1>Projects</h1><p class=\"hint\">Only projects visible to this account are shown. Availability explains why a project cannot currently run.</p>
    <div class=\"panel\"><table><thead><tr><th>Project</th><th>Registry</th><th>Availability</th><th>Pending decisions</th><th>Active missions</th><th>Sessions</th></tr></thead>
    <tbody>{''.join(rendered) or '<tr><td colspan=6>No visible projects.</td></tr>'}</tbody></table></div>"""
    return _page("CodexBridge Control · Projects", body, active="projects")


_DECISION_JS = r"""
async function resolveDecision(form, outcome) {
  if (form.dataset.busy === "true") return;
  const question = outcome === "approve" ? "Approve this mission?" : "Reject this mission?";
  if (!window.confirm(question)) return;
  form.dataset.busy = "true";
  form.querySelectorAll("button").forEach(function (b) { b.disabled = true; });
  const reason = form.querySelector("textarea")?.value.trim() || "";
  const endpoint = form.dataset.endpoint.replace(/\/(approve|reject)$/, "/" + outcome);
  const body = outcome === "approve" ? { confirm: true, reason: reason || undefined } : { reason: reason || "Rejected by operator" };
  const csrf = document.cookie.match(/(?:^|; )codexbridge_control_csrf=([^;]*)/);
  try {
    const response = await fetch(endpoint, { method: "POST", headers: {
      "Content-Type": "application/json", "X-CSRF-Token": csrf ? decodeURIComponent(csrf[1]) : "",
      "If-Match": form.dataset.etag, "Idempotency-Key": crypto.randomUUID()
    }, body: JSON.stringify(body) });
    const data = await response.json().catch(function () { return {}; });
    if (!response.ok) throw new Error(data.message || response.status + " " + response.statusText);
    location.reload();
  } catch (error) {
    form.dataset.busy = "false"; form.querySelectorAll("button").forEach(function (b) { b.disabled = false; });
    form.querySelector(".error").textContent = error.message;
  }
}
document.querySelectorAll(".decision-action").forEach(function (form) {
  form.addEventListener("submit", function (event) { event.preventDefault(); resolveDecision(form, form.dataset.outcome); });
});
""".strip()


@router.get("/decisions", response_class=HTMLResponse)
async def control_decisions(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """One administrative inbox; approval writes go through the real decision API."""
    principal = await _control_page_principal(request, permissions.DECISIONS_READ, session)
    if isinstance(principal, RedirectResponse):
        return principal
    projects = visible_projects(principal)
    rows = await store.list_decisions_page(session, project_ids=projects, decision_states=["pending"], limit=50)
    can_decide = permissions.is_allowed(principal, permissions.DECISIONS_DECIDE)
    rendered = []
    for row in rows[:50]:
        dto = _decision_dto(row)
        public_id = _decision_public_id(row)
        controls = ""
        if can_decide:
            controls = f"""<form class=\"decision-action\" data-endpoint=\"/control/api/decisions/{_e(public_id)}/approve\" data-outcome=\"approve\" data-etag=\"{_e(concurrency.etag_for(row.revision))}\">
            <textarea placeholder=\"Optional reason\"></textarea><button class=\"primary\" type=\"submit\">Approve</button><button class=\"danger\" type=\"button\" onclick=\"this.form.dataset.outcome='reject'; this.form.requestSubmit()\">Reject</button><span class=\"error\"></span></form>"""
        else:
            controls = '<span class="muted">Read-only: decisions.decide required.</span>'
        rendered.append(f"""<tr><td><code>{_e(public_id)}</code><br><span class=\"muted\">{_e(dto.get('decisionType'))}</span></td>
        <td><code>{_e(dto.get('projectId'))}</code></td><td>{_e(dto.get('request'))}</td><td>{_e(dto.get('risk'))}</td><td>{controls}</td></tr>""")
    script = f"<script>{_DECISION_JS}</script>" if can_decide and rows else ""
    body = f"""<h1>Decisions</h1><p class=\"hint\">{len(rows)} pending decision(s). Approval and rejection are audited by the Gateway; the visible revision prevents stale actions.</p>
    <div class=\"panel\"><table><thead><tr><th>Decision</th><th>Project</th><th>Request</th><th>Risk</th><th>Action</th></tr></thead>
    <tbody>{''.join(rendered) or '<tr><td colspan=5>No pending decisions.</td></tr>'}</tbody></table></div>{script}"""
    return _page("CodexBridge Control · Decisions", body, active="decisions")


# ---------------------------------------------------------------------------
# GET /control/nodes/{node_id} — node detail
# ---------------------------------------------------------------------------


def _capabilities_section(dto: dict) -> str:
    caps = ", ".join(_e(c) for c in dto.get("capabilities") or []) or "&mdash;"
    engine_rows = []
    for engine in dto.get("engines") or []:
        engine_rows.append(
            f"""<tr>
  <td>{_e(engine.get('engine'))}</td>
  <td>{'yes' if engine.get('implemented') else 'no'}</td>
  <td>{'yes' if engine.get('available') else 'no'}</td>
  <td>{_e(engine.get('version')) or '&mdash;'}</td>
  <td>{_e(engine.get('detail')) or '&mdash;'}</td>
</tr>"""
        )
    engines_table = (
        "<table><thead><tr><th>Engine</th><th>Implemented</th><th>Available</th>"
        "<th>Version</th><th>Detail</th></tr></thead>"
        f"<tbody>{''.join(engine_rows) or '<tr><td colspan=5>No engines reported.</td></tr>'}</tbody></table>"
    )
    return f"""
    <h2>Capabilities &amp; engines</h2>
    <p>Announced capabilities: {caps}</p>
    <p class="hint">OS: {_e(dto.get('os')) or '&mdash;'} &middot; Arch: {_e(dto.get('arch')) or '&mdash;'}
       &middot; Max concurrent tasks: {_e(dto.get('maxConcurrentTasks')) or '&mdash;'}
       &middot; Discovery roots configured: {_e(dto.get('discoveryRootCount')) if dto.get('discoveryRootCount') is not None else '&mdash;'}</p>
    {engines_table}
    """


def _candidate_row(node_id: str, dto: dict, *, decidable: bool) -> str:
    """One `<tr>` for the candidates table.

    Every dynamic value a form needs to submit later (`resourceId`) travels as
    an `data-*` attribute, HTML-escaped through `_e` like everything else on
    this row -- never spliced into an inline `onsubmit="...(...)"` JS-call
    string. `project_id`/`resourceId` are both operator- or node-supplied text
    with no character allowlist enforced upstream (`shared.protocol.
    NewProjectSpec.project_id` is a bare length-bounded `str`), so building a
    JS argument list by Python string interpolation would be exactly the
    injection `_e` exists to close for HTML text -- `data-*` plus a delegated
    listener (`_CONTROL_JS` below) reads the value back through `dataset`, which
    never re-parses it as code.
    """
    actions = ""
    if decidable:
        actions = f"""
    <button type="button" data-dialog-target="adopt-{_e(dto['id'])}">Adopt</button>
    <button type="button" class="danger" data-dialog-target="deny-{_e(dto['id'])}">Deny</button>
    <dialog id="adopt-{_e(dto['id'])}" aria-labelledby="adopt-title-{_e(dto['id'])}">
      <h3 id="adopt-title-{_e(dto['id'])}">Adopt {_e(dto.get('suggestedName') or 'candidate')}</h3>
      <p class="hint">Choose an existing project or explicitly create a new one. Opening this dialog does not change Gateway state.</p>
      <form class="control-adopt" data-resource-id="{_e(dto['id'])}">
        <label>Existing project ID <input type="text" name="projectId" placeholder="project id" /></label>
        <p class="muted">Or new project</p>
        <label>Project ID <input type="text" name="newProjectId" placeholder="new project id" /></label>
        <label>Project name <input type="text" name="newProjectName" placeholder="new project name" /></label>
        <fieldset class="capabilities"><legend>Capabilities to grant</legend>{_capability_checkboxes(checked=frozenset({Capability.READ, Capability.TEST}))}</fieldset>
        <menu><button type="button" class="cancel-dialog">Cancel</button><button class="primary" type="submit">Confirm adoption</button></menu>
      </form>
    </dialog>
    <dialog id="deny-{_e(dto['id'])}" aria-labelledby="deny-title-{_e(dto['id'])}">
      <h3 id="deny-title-{_e(dto['id'])}">Deny candidate?</h3><p>This explicit confirmation records the denial for this discovery.</p>
      <form class="control-deny" data-resource-id="{_e(dto['id'])}"><menu><button type="button" class="cancel-dialog">Cancel</button><button class="danger" type="submit">Confirm denial</button></menu></form>
    </dialog>
    <div class="error" id="err-{_e(dto['id'])}"></div>
    """
    technical = f'''<div class="technical-block">
      <span class="technical"><strong>Path</strong> {_compact(dto.get("resourcePath"))}</span>
      <span class="technical"><strong>Root</strong> {_compact(dto.get("rootPath"))}</span>
      <span class="technical"><strong>Remote</strong> {_compact(dto.get("remoteUrl"))}</span>
    </div>'''
    return f"""<tr>
  <td data-label="Candidate"><strong>{_e(dto.get('suggestedName') or 'Unnamed project')}</strong><br><span class="technical">UUID: <code title="{_e(dto['id'])}">{_e(dto['id'])}</code></span></td>
  <td data-label="State">{_e(dto['state'])}</td>
  <td data-label="Technical details">{technical}</td>
  <td data-label="Actions"><div class="action-stack">{actions}</div></td>
</tr>"""


def _authorization_section(
    node_id: str,
    *,
    project_ids: list[str],
    active: dict[str, dict],
    names: dict[str, str],
    can_manage: bool,
) -> str:
    """The authorization table for one node.

    `project_ids` is every project this node has an adoption or an active
    authorization for -- not just `active.keys()`. An `ADOPTED` project with
    no capability grant yet has no `project_authorizations` row at all
    (`docs/control-plane.md`, "Adoption does not automatically grant every
    operational capability"), and that is exactly the project an operator
    most needs a Grant form for; showing only rows that already have one
    would hide the one action this section exists to offer.

    Injection note: see `_candidate_row`'s docstring -- `project_id` is
    operator-chosen text with no character allowlist, so it travels as an
    escaped `data-project-id` attribute, never spliced into an inline
    `onsubmit="...(...)"` call.
    """
    if not project_ids:
        rows = "<tr><td colspan=4>No project has been adopted or authorized on this node yet.</td></tr>"
    else:
        rendered = []
        for project_id in project_ids:
            row = active.get(project_id)
            granted_caps = (row or {}).get("capabilities") or []
            caps = (
                '<span class="tag tag-ok">Granted</span> '
                + ", ".join(_e(c) for c in granted_caps)
                if row is not None else
                '<span class="tag tag-unknown">Not granted</span>'
            )
            granted_by = _e((row or {}).get("grantedBy")) if row is not None else "Unknown"
            manage_controls = ""
            if can_manage:
                revoke_button = (
                    f'<form class="control-revoke" data-project-id="{_e(project_id)}">'
                    '<button type="submit">Revoke</button></form>'
                    if row is not None
                    else ""
                )
                manage_controls = f"""
        <form class="control-grant" data-project-id="{_e(project_id)}">
          {_capability_checkboxes()}
          <button type="submit">Grant</button>
        </form>
        {revoke_button}
        <div class="error" id="err-auth-{_e(project_id)}"></div>
        """
            rendered.append(
                f"""<tr>
  <td>{_e(names.get(project_id, project_id))} <span class="hint">({_e(project_id)})</span></td>
  <td><strong>{caps}</strong><br><span class="muted">Only explicit project authorization is shown here; node announcements are not grants.</span></td>
  <td>{granted_by}</td>
  <td>{manage_controls}</td>
</tr>"""
            )
        rows = "".join(rendered)

    note = ""
    if not can_manage:
        note = (
            '<p class="warn">This account can view authorizations but lacks '
            "<code>nodes.authorizations.manage</code> — Grant/Revoke controls are hidden.</p>"
        )
    warn = (
        '<p class="warn">Granting <code>modify</code> or <code>deliver</code> additionally requires '
        "<code>can_approve_sensitive</code> or the <code>admin</code> role — a request without either "
        "gets a real <code>403</code> from the server below, shown as reported, never a generic error.</p>"
    )
    return f"""
    <h2>Authorizations</h2>
    {note}
    {warn}
    <table><thead><tr><th>Project</th><th>Active capabilities</th><th>Granted by</th><th>Actions</th></tr></thead>
    <tbody>{rows}</tbody></table>
    """


@router.get("/nodes/{node_id}", response_class=HTMLResponse)
async def control_node_detail(
    node_id: str,
    request: Request,
    cursor: str | None = Query(default=None),
    state: str | None = Query(default=None),
    tab: str = Query(default="overview"),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    principal = await _control_page_principal(request, permissions.NODES_READ, session)
    if isinstance(principal, RedirectResponse):
        return principal
    if tab not in {"overview", "capabilities", "candidates", "authorizations"}:
        raise HTTPException(status_code=400, detail="Unknown node tab.")
    row = await store.get_node(session, node_id)
    if row is None:
        raise HTTPException(status_code=404, detail="No such node.")
    node, executor = row
    dto = _node_dto(node, executor)

    can_view_candidates = permissions.is_allowed(principal, permissions.NODES_DISCOVERIES_READ)
    can_decide = permissions.is_allowed(principal, permissions.NODES_DISCOVERIES_DECIDE)
    can_manage_auth = permissions.is_allowed(principal, permissions.NODES_AUTHORIZATIONS_MANAGE)

    token = ""
    dtos: list[dict] = []

    tab_items = (
        ("overview", "Overview / Details"),
        ("capabilities", "Capabilities & Engines"),
        ("candidates", "Discovered Candidates"),
        ("authorizations", "Authorizations"),
    )
    tab_links = []
    for key, label in tab_items:
        query = f"?tab={key}"
        if key == "candidates":
            preserved = []
            if cursor:
                preserved.append(f"cursor={quote(cursor, safe='')}")
            if state:
                preserved.append(f"state={quote(state, safe='')}")
            if preserved:
                query += "&" + "&".join(preserved)
        current = ' aria-current="page"' if tab == key else ""
        tab_links.append(f'<a class="node-tab" href="/control/nodes/{_e(node_id)}{query}"{current}>{label}</a>')
    tabs = '<nav class="node-tabs" aria-label="Node sections">' + "".join(tab_links) + "</nav>"

    candidates_section = ""
    if tab == "candidates" and can_view_candidates:
        scope = pagination.scope_digest(f"/control/nodes/{node_id}/discovered-resources", {"state": state})
        after_id = None
        if cursor:
            try:
                after_id = pagination.decode_cursor(scope, cursor, expect={"id": str})["id"]
            except ApiError as exc:
                raise HTTPException(status_code=400, detail=exc.message) from exc
        candidate_rows = await store.list_discovered_resources_page(
            session, node_id, state=state, after=after_id, limit=CANDIDATES_PAGE_SIZE
        )
        page, info = pagination.paginate(
            candidate_rows, limit=CANDIDATES_PAGE_SIZE, scope=scope, position_of=lambda r: {"id": r.id}
        )
        dtos = [_discovered_resource_dto(r) for r in page]
        table_rows = "".join(
            _candidate_row(node_id, d, decidable=can_decide and d["state"] in {"discovered", "stale"})
            for d in dtos
        )
        next_link = ""
        if info["hasMore"] and info["nextCursor"]:
            state_qs = f"&state={_e(state)}" if state else ""
            next_link = (
                f'<p><a href="/control/nodes/{_e(node_id)}?tab=candidates&cursor={_e(info["nextCursor"])}{state_qs}">'
                "Next page &rarr;</a></p>"
            )
        candidates_section = f"""
        <h2>Discovered candidates</h2>
        <p class="hint">Technical values are shortened for scanning; hover or focus them to inspect the complete value.</p>
        <div class="panel"><table class="candidate-table"><thead><tr><th>Candidate</th><th>State</th><th>Technical details</th><th>Actions</th></tr></thead>
        <tbody>{table_rows or '<tr><td colspan=4>No discovered candidates.</td></tr>'}</tbody></table></div>
        {next_link}
        """
        if not can_decide:
            candidates_section += (
                '<p class="warn">This account can view candidates but lacks '
                "<code>nodes.discoveries.decide</code> — Adopt/Deny controls are hidden.</p>"
            )
    elif tab == "candidates":
        candidates_section = (
            '<h2>Discovered candidates</h2><p class="warn">This account lacks '
            "<code>nodes.discoveries.read</code> — candidates are hidden.</p>"
        )

    authorization_section = ""
    if tab == "authorizations" and can_view_candidates:
        # Every project this node has an adoption or an active authorization
        # for: the candidates just fetched contribute adopted-but-maybe-not-
        # yet-authorized project ids (an `ADOPTED` row with no capability
        # grant has no `project_authorizations` row at all -- see
        # `_authorization_section`'s own docstring), and `list_active_
        # authorizations_for_node` contributes the source of truth for what
        # is actually granted. Neither alone is the full set an operator
        # needs to see.
        adopted_ids = set(await store.list_adopted_project_ids_for_node(session, node_id))
        active_rows = await store.list_active_authorizations_for_node(session, node_id)
        active = {row.project_id: _authorization_dto(row) for row in active_rows}
        project_ids = sorted(adopted_ids | set(active.keys()))
        names = await store.get_project_names(session, project_ids)
        authorization_section = _authorization_section(
            node_id, project_ids=project_ids, active=active, names=names, can_manage=can_manage_auth
        )
    elif tab == "authorizations":
        authorization_section = (
            '<h2>Authorizations</h2><p class="warn">This account lacks '
            "<code>nodes.discoveries.read</code> — authorizations are hidden.</p>"
        )

    script = ""
    if tab in {"candidates", "authorizations"} and (can_decide or can_manage_auth):
        # `json.dumps`, not Python's `!r`: `token` is server-generated and
        # already URL-safe, but `node_id` is operator-chosen text with no
        # character allowlist (see `_candidate_row`'s docstring) -- `json.
        # dumps` is the one function here guaranteed to produce a valid,
        # correctly-escaped JS string literal for either.
        script = (
            "<script>\n"
            f"const CB_NODE_ID = {json.dumps(node_id)};\n"
            f"{_CONTROL_JS}\n"
            "</script>"
        )

    breadcrumbs = f'<p class="breadcrumb"><a href="/control">Control</a> / <a href="/control/nodes">Nodes</a> / <strong>{_e(dto["displayName"])}</strong></p>'
    overview = _node_status_section(dto) + "<h2>Overview / Details</h2><p class=\"hint\">Connectivity, admission, health and inventory facts are computed from the node registry and its latest executor observation.</p>"
    body = f"""
    <div class="page-header"><div><h1>{_e(dto['displayName'])}</h1><p class="technical">Node id: <code title="{_e(node.id)}">{_e(node.id)}</code></p></div></div>
    {tabs}
    {overview if tab == "overview" else ""}
    {_capabilities_section(dto) if tab == "capabilities" else ""}
    {candidates_section}
    {authorization_section}
    {script}
    """
    return _page(f"CodexBridge Control · {dto['displayName']}", body, active="nodes", breadcrumbs=breadcrumbs)


# ---------------------------------------------------------------------------
# GET /control/invite — node enrollment invite
# ---------------------------------------------------------------------------


@router.get("/invite", response_class=HTMLResponse)
async def control_invite(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    principal = await _control_principal(request, permissions.NODES_READ, session)
    can_invite = permissions.is_allowed(principal, permissions.NODES_INVITE)

    if not can_invite:
        body = """
    <h1>Invite a node</h1>
    <p class="warn">This account lacks permission to issue node invites.</p>
"""
        return _page("CodexBridge Control · Invite a node", body, active="nodes")

    gateway_url = settings.public_base_url.rstrip("/")

    script = f"""
    <script>
    const CB_GATEWAY_URL = {json.dumps(gateway_url)};
    document.getElementById("invite-form").addEventListener("submit", async function (evt) {{
      evt.preventDefault();
      const errorEl = document.getElementById("invite-error");
      const resultEl = document.getElementById("invite-result");
      errorEl.textContent = "";
      resultEl.style.display = "none";
      const hint = document.getElementById("displayNameHint").value.trim();
      try {{
        const csrf = document.cookie.match(/(?:^|; )codexbridge_control_csrf=([^;]*)/);
        const resp = await fetch("/control/api/nodes/invite", {{
          method: "POST",
          headers: {{
            "X-CSRF-Token": csrf ? decodeURIComponent(csrf[1]) : "",
            "Content-Type": "application/json"
          }},
          body: JSON.stringify({{ displayNameHint: hint || undefined }})
        }});
        const data = await resp.json().catch(function () {{ return {{}}; }});
        if (!resp.ok) {{
          throw new Error((data && data.message) || (resp.status + " " + resp.statusText));
        }}
        document.getElementById("result-token").textContent = data.inviteToken || "";
        document.getElementById("result-expires").textContent = data.expiresAt || "";
        const hintArg = hint || "<HINT>";
        document.getElementById("result-command").textContent =
          "python3 scripts/enroll_node.py --gateway-url " + CB_GATEWAY_URL +
          " --invite-token " + (data.inviteToken || "") +
          " --display-name " + hintArg;
        resultEl.style.display = "block";
      }} catch (err) {{
        errorEl.textContent = err.message || String(err);
      }}
    }});
    </script>
"""

    body = f"""
    <h1>Invite a node</h1>
    <p class="hint">Issue a one-time enrollment token to admit a new Bridge Node into the fleet.</p>

    <form id="invite-form">
      <p>
        <label for="displayNameHint"><strong>Node display name hint</strong></label><br />
        <input type="text" id="displayNameHint" name="displayNameHint" placeholder="e.g. devel3, workstation-gpu" size="40" />
      </p>
      <p>
        <button type="submit">Generate Invite</button>
      </p>
    </form>

    <div id="invite-error" class="error"></div>

    <div id="invite-result" class="notice" style="display: none; margin-top: 1.5rem;">
      <h2>Invite Generated</h2>
      <p><strong>Invite token:</strong> <code id="result-token"></code></p>
      <p><strong>Expires at:</strong> <span id="result-expires"></span></p>
      <p><strong>Ready-to-copy command:</strong></p>
      <pre><code id="result-command">python3 scripts/enroll_node.py --gateway-url {_e(gateway_url)} --invite-token &lt;TOKEN&gt; --display-name &lt;HINT&gt;</code></pre>
      <p class="hint">Running this script on the node calls <code>POST /api/v1/nodes/enroll</code> and saves the generated machine token locally.</p>
    </div>
    {script}
"""
    return _page("CodexBridge Control · Invite a node", body, active="nodes")
