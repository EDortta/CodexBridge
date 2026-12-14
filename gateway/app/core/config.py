from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from gateway.app.version import APP_VERSION
from shared.protocol import (
    AgentEngine,
    DEFAULT_CANCEL_REPLAY_MAX_AGE_SECONDS,
    DEFAULT_CONTROL_REPLAY_MAX_AGE_SECONDS,
    MAX_REPLAY_MAX_AGE_SECONDS,
)


class Settings(BaseSettings):
    app_name: str = "codex-bridge-gateway"
    app_version: str = APP_VERSION
    # Build or commit identifier, reported by GET /api/version when set. Left
    # unset in development; the deploy pipeline is expected to inject it.
    # Never put anything secret here: this endpoint is unauthenticated.
    build_revision: str | None = None
    environment: str = "development"
    bind_host: str = "0.0.0.0"
    bind_port: int = 8080
    database_url: str = "sqlite+aiosqlite:///./codex_bridge.db"
    registry_file: str = str(Path("examples/registry.json").resolve())
    # Where the accounts that may sign in are read from. Deliberately NOT
    # `examples/users.json`: that file ships one `admin` account whose plaintext
    # is committed in this repository, and `POST /api/v1/auth/sign-in` (issue #4)
    # made it reachable with one unauthenticated JSON body — no client
    # registration, no redirect allowlist, no PKCE. A default that resolves to a
    # published credential is a shipped secret (`security-standards.md` §1).
    #
    # An unconfigured deployment therefore has no registry at all: the file is
    # absent, `load_user_registry` returns empty, and every sign-in is refused at
    # the same cost as any other. Fail-closed, per `design-standards.md` §6.
    # Development sets `CODEX_BRIDGE_USER_REGISTRY_FILE` like production does.
    user_registry_file: str = "/etc/codex-bridge/users.json"
    public_base_url: str = "https://codexbridge.inovacaosistemas.com.br"
    # Browser CSRF checks use this explicit externally visible Control origin.
    # It is intentionally separate from public_base_url: OAuth issuer and
    # redirects keep their existing canonical URL when Control is exposed on a
    # non-default port (for example https://host:8443).
    control_origin_url: str | None = None
    mcp_auth_mode: str = "bearer"
    mcp_bearer_token: str = Field(default="change-me")
    mcp_bearer_tokens: str | None = None
    oauth_issuer_url: str | None = None
    oauth_allowed_client_ids: str = "chatgpt-codexbridge"
    oauth_allowed_redirect_uri_prefixes: str = "https://chatgpt.com,https://chat.openai.com,https://auth.openai.com"
    oauth_default_scopes: str = (
        "codexbridge.read codexbridge.task.submit codexbridge.task.cancel "
        "codexbridge.issues.write codexbridge.conversations.write "
        "codexbridge.reminders.write codexbridge.reminders.read codexbridge.notifications.manage"
    )
    # WK-20260830-chatgpt-entry-provider-and-delivery, issue #71/#72. A
    # reminder still needs BOTH the scope above (granted per-user via OAuth,
    # like every other capability here) AND these two set on the gateway
    # itself -- unset means the feature is off for every user regardless of
    # scope, with an actionable error rather than a silent no-op or a crash.
    google_calendar_credentials_file: str | None = None
    google_calendar_id: str | None = None
    # WK-20260830-chatgpt-entry-provider-and-delivery, issue #70. A path
    # reference, never the secret itself — points at a `key=value` file in
    # this ecosystem's existing `~/.config/credentials/email/*.conf` shape
    # (`account`, `app_password`, `smtp_host`, `smtp_port`).
    # `notify.notify_task_finished` refuses a file with any group/other
    # permission bit set. Unset — either of the two — disables the
    # completion email with no other effect: the rest of the gateway is
    # unaffected either way (`gateway/app/services/notify.py`).
    notification_email_config_file: str | None = None
    # Fixed recipient for task-finished notifications, set by the operator —
    # deliberately not `task.requested_by_email`: see
    # `docs/required-reading.md`, "Fontes locais — fora do checkout".
    notification_to: str | None = None
    # Explicit opt-in for OAuth clients eligible for rotating refresh tokens.
    # Separate from the mobile refresh grant; empty disables browser refresh.
    oauth_refresh_client_ids: str = "chatgpt-codexbridge"
    # 365-day absolute browser authorization lifetime; refresh rotation retains
    # the original deadline. Access tokens remain short-lived (1 hour).
    oauth_browser_refresh_ttl_seconds: int = 31536000
    oauth_access_token_ttl_seconds: int = 3600
    oauth_authorization_code_ttl_seconds: int = 600
    # Absolute lifetime of a mobile sign-in (issue #4). Rotation carries this
    # expiry forward unchanged rather than extending it, so a stolen refresh
    # token cannot be turned into an unbounded session: 30 days after signing
    # in, the operator signs in again.
    oauth_refresh_token_ttl_seconds: int = 2592000
    oauth_allow_unauthenticated_discovery: bool = True
    # Control cookie sessions: short absolute lifetime plus bounded idle time.
    control_session_absolute_ttl_seconds: int = 28800
    control_session_idle_ttl_seconds: int = 1800
    # How long an audit row is kept. `POST /api/v1/auth/sign-in` is the first
    # unauthenticated write path into `audit_events` — every other `record_event`
    # call site sits behind authentication — so a rejected attempt commits a row,
    # and the rate limiter's ceiling of 120/minute/bucket is a ceiling on the
    # write rate, not on the table. Nothing else ever removed one.
    #
    # Zero or negative disables the sweep, for an operator who exports the table
    # elsewhere and wants it kept whole. That is an explicit opt-in to unbounded
    # growth, not the default.
    audit_event_retention_days: int = 90
    metrics_enabled: bool = True
    max_log_chunk_chars: int = 4000
    max_result_chars: int = 200000
    diff_max_chars: int = 120000
    # Conversational MCP calls may omit `engine`. Keep Claude as the historical
    # default, but let each gateway choose a runner that is actually usable in
    # its deployment (for example, Codex when Claude subscription access is
    # disabled). `tools/list` and `start_development_task` both read this one
    # value so the advertised JSON Schema can never disagree with execution.
    default_engine: AgentEngine = AgentEngine.CLAUDE
    # How long after its last heartbeat an executor is still presented as
    # connected (`store.executor_is_live`, issue #5). `ExecutorModel.connected`
    # is flipped false only by a graceful WebSocket disconnect
    # (`AgentHub.unregister`); an abrupt process kill on the executor side runs
    # no such handler, so without this window a dead executor reads
    # "connected" on the projects dashboard forever. Default is eight times the
    # agent's 15s heartbeat interval (`docs/architecture.md`).
    reconnect_grace_seconds: int = 120
    # How long a cancelled-but-unacknowledged task stays worth resending
    # `task.cancel` for on executor reconnect (issue #17). Bounded rather than
    # indefinite: an executor that reappears long after a cancellation was
    # issued has almost certainly already finished or been redeployed. The
    # default here (24h) is not, on its own, generous against every possible
    # deployment — `ProjectRegistration.max_timeout_seconds` has no enforced
    # upper bound and the schema accepts up to 86400s
    # (`shared/protocol.py`), so a project registered at the ceiling can have
    # a run still legitimately in flight when this window closes. What makes
    # the window safe either way is that the executor now resolves an unknown
    # cancel on its own: `CodexRunner.cancel` returning `False` still gets an
    # unconditional `task.cancelled` back (issue #17 council, "the claim
    # auditor" / "the second caller") because "not running here" satisfies a
    # cancel's postcondition regardless of whether a live process was
    # actually killed — so a replay that fires is never left waiting on an
    # ack that can't arrive. Past the window, the task is left CANCELLED with
    # no further replay — trimming stale noise, not correctness.
    #
    # Zero disables replay for practically every task (the cutoff lands at
    # "now", which no past cancellation can satisfy) — unlike
    # `audit_event_retention_days`, this is not a documented opt-in shape,
    # just what the comparison does at the boundary. It fails toward the safe
    # direction (no replay, not "replay everything"). Negative values are
    # rejected at startup (`ge=0`) rather than treated as "disable further" —
    # a negative window is nonsensical, and a prior version of this comment
    # claimed negative values disabled replay too, which stopped being true
    # the moment `ge=0` shipped (issue #17 council round 2, "the claim
    # auditor"). Capped at `MAX_REPLAY_MAX_AGE_SECONDS`:
    # `datetime.now(tz) - timedelta(seconds=...)` raises `OverflowError` for
    # values anywhere near a `timedelta`'s actual ceiling, and that raise
    # happens inside `AgentHub.register()` after `websocket.accept()` — every
    # executor would fail to ever finish registering (issue #17 council, "the
    # second caller").
    cancel_replay_max_age_seconds: int = Field(
        default=DEFAULT_CANCEL_REPLAY_MAX_AGE_SECONDS, ge=0, le=MAX_REPLAY_MAX_AGE_SECONDS
    )
    # Same bound, for tasks stuck in PAUSING/RESUMING/RESTARTING with no
    # `task.ack` (issue #17 council, "the sweep skeptic": this replay had no
    # bound at all before, unlike its cancel sibling above). A separate
    # setting rather than reusing `cancel_replay_max_age_seconds` — the two
    # already shipped as independent, differently-named env vars once cancel
    # replay's TTL existed alone, and renaming a shipped knob to widen its
    # scope is a silent breaking change for whoever already set it.
    control_replay_max_age_seconds: int = Field(
        default=DEFAULT_CONTROL_REPLAY_MAX_AGE_SECONDS, ge=0, le=MAX_REPLAY_MAX_AGE_SECONDS
    )
    rate_limit_window_seconds: int = 60
    rate_limit_requests_per_window: int = 120
    # Signs mobile-API pagination cursors. Unset means a random per-process
    # secret: cursors then stop working across a restart or a second replica,
    # which fails safe (the client restarts pagination) instead of trusting a
    # cursor this process never issued. Set it when running more than one.
    api_cursor_secret: str | None = None
    # Addresses or CIDRs of the proxies in front of this process, comma
    # separated (e.g. "127.0.0.1,192.168.71.0/24"). The client is the rightmost
    # X-Forwarded-For entry that is NOT one of these.
    #
    # Not a hop COUNT, because this deployment has two ingress paths of
    # different lengths — direct (8443 published to nginx's internal 443, one
    # entry) and via dom1 (dom1 nginx -> edge proxy -> frida nginx, three) — so
    # any fixed number is wrong for one of them.
    #
    # Defaults to the loopback reverse proxy, which is what this deployment
    # actually has: measured on frida, nginx is the only hop that appends and
    # the gateway's peer is 127.0.0.1. Leaving it unset shipped every anonymous
    # caller into one shared bucket — the defect the rewrite exists to remove,
    # reintroduced as a default. Set to "" to disable header trust entirely.
    #
    # A gateway with no proxy in front is unaffected: no X-Forwarded-For arrives,
    # so the setting is never consulted, and a forged header from a direct client
    # is ignored because that peer is not in this list.
    api_trusted_proxies: str | None = "127.0.0.1"
    # Whether GET /ready reports executor connectivity. Off by default: the
    # endpoint is unauthenticated, and the boolean is a presence signal about the
    # operator's machines — pollable from outside to chart when they are online.
    # /metrics is already restricted to localhost at the proxy for the same
    # reason. Turn on only if that exposure is acceptable.
    ready_expose_executor_state: bool = False
    # How long a readiness probe result is reused. /ready must stay cheap under
    # unauthenticated load: without this, each anonymous request took a
    # connection from the same pool that serves the API, and enough of them made
    # the gateway report itself database-down and ask to be pulled from rotation.
    ready_cache_seconds: float = 5.0
    # The one directory artifact bytes may be read from (issue #11).
    # `ArtifactModel.storage_path` is relative to it and never leaves the
    # server; `gateway/app/services/artifact_storage.py` resolves the pair and
    # refuses anything that lands outside this root, symlinks included.
    #
    # Absolute at import, the same idiom `registry_file` above uses — and it is
    # worth being exact about what that does and does not buy, because the
    # obvious reading of it is wrong. `Path(...).resolve()` resolves against the
    # **current working directory at import time**, not against the checkout, so
    # the default still moves with the directory the service was started from:
    # `cd /tmp && python -m gateway` yields `/tmp/data/artifacts`. What it buys
    # is that the value is absolute once read, so nothing later re-interprets it
    # against a different cwd — not a stable location. Treat the default as a
    # development convenience only; **a deployment sets
    # `CODEX_BRIDGE_ARTIFACTS_ROOT` explicitly**, which is what `.env.example`
    # says. (Changing the idiom would convert `registry_file` too, which is a
    # declared refactor and not this issue's — `design-standards.md` §7.)
    #
    # The directory does not have to exist: with no producer of artifacts in
    # this build, an absent root simply means every artifact's content is
    # missing, which the download endpoint answers as a typed 404.
    artifacts_root: str = str(Path("data/artifacts").resolve())
    # How long a minted artifact download token is accepted, in seconds. Short
    # on purpose: it is a bearer credential for bytes, carried by whatever
    # downloader the phone hands the transfer to. Five minutes is enough to
    # start (and to resume) a download and short enough that a leaked one is
    # worth little. Floored at 30s and capped at an hour by
    # `effective_artifact_download_token_ttl_seconds` — a zero or negative TTL
    # would mint credentials that are already dead, and an unbounded one turns
    # a short-lived grant into a permanent link.
    artifact_download_token_ttl_seconds: int = 300

    def effective_artifact_download_token_ttl_seconds(self) -> int:
        return max(30, min(3600, int(self.artifact_download_token_ttl_seconds)))

    # --- GET /api/v1/events/stream (issue #13) ----------------------------
    #
    # The stream polls `audit_events` for `id > cursor` on a timer. That is the
    # honest shape for this backend: there is one gateway process, the writes
    # already land in a table, and a pub/sub bus would be a second delivery path
    # to keep correct with no second consumer (docs/limits.md: no speculative
    # architecture expansion).
    event_stream_poll_interval_seconds: float = 1.0
    # A comment (`: keep-alive`) on an otherwise idle stream. Must stay well
    # under the front door's `proxy_read_timeout` (nginx default 60s), or an
    # idle stream is killed by the proxy and every client reconnects on a timer
    # it did not choose.
    event_stream_heartbeat_seconds: float = 15.0
    # How long one stream is allowed to live before the server closes it with a
    # `stream.closed` frame. Bounded on purpose: an unbounded stream holds a
    # worker slot and a connection through every deploy and every network
    # change, and the client already knows how to resume exactly
    # (`Last-Event-ID`). 0 or less means "one pass, then close", which is what
    # tests use.
    event_stream_max_duration_seconds: float = 900.0
    # Concurrent streams this process will serve. The rate limiter bounds the
    # request *rate*, not the number of connections held open — 120 accepted
    # requests per minute per bucket is 120 live streams, each taking a database
    # session every poll. This is the ceiling that actually bounds that, and
    # exceeding it answers 503 with Retry-After rather than degrading the API
    # everything else shares.
    #
    # **8, not 32, and the number is chosen against the connection pool.**
    # `gateway/app/db/session.py` builds the engine with SQLAlchemy's defaults:
    # `pool_size=5` plus `max_overflow=10` is a hard ceiling of **15**
    # connections, shared with every other endpoint. A stream takes one from
    # that pool on every poll. At 32 the ceiling was more than twice the pool it
    # is documented to protect, so a slow poll — the state a missing index or a
    # large `audit_events` produces — would have exhausted the pool and made
    # real requests block for the 30s `pool_timeout`. That is not hypothetical:
    # `routes/probes.py` records the production incident with exactly that
    # shape, where the resulting TimeoutError was reported as
    # `database: unavailable` and the gateway asked to be pulled from rotation.
    # Raising this above the pool means raising the pool with it.
    event_stream_max_concurrent: int = 8
    # Concurrent streams one actor may hold. Without it the process ceiling is
    # not a share: one read-only token could take every slot and answer 503 to
    # every other principal, administrators included, for as long as it held its
    # connections. Two is a phone and a tablet; a third device reconnects when
    # one of them ends.
    event_stream_max_per_actor: int = 2
    # Rows one poll may deliver. Bounds the work a single iteration can do when
    # a client resumes from far behind; the next iteration continues immediately
    # because the cursor advanced.
    event_stream_batch_limit: int = 200

    def effective_event_stream_poll_interval(self) -> float:
        # Floored, not honoured: a zero interval is a busy loop that queries the
        # database as fast as the event loop allows, which is a self-inflicted
        # denial of service on the pool every other endpoint shares. Same
        # reasoning as `effective_ready_cache_seconds` below.
        return max(0.05, float(self.event_stream_poll_interval_seconds))

    def effective_event_stream_batch_limit(self) -> int:
        return max(1, min(int(self.event_stream_batch_limit), 500))

    def effective_ready_cache_seconds(self) -> float:
        # A zero or negative TTL disables caching and restores the DoS the cache
        # exists to prevent, so it is floored rather than honoured.
        return max(0.5, float(self.ready_cache_seconds))

    def accepted_mcp_tokens(self) -> set[str]:
        tokens = {self.mcp_bearer_token}
        if self.mcp_bearer_tokens:
            tokens.update(token.strip() for token in self.mcp_bearer_tokens.split(",") if token.strip())
        return tokens

    def oauth_client_ids(self) -> set[str]:
        return {item.strip() for item in self.oauth_allowed_client_ids.split(",") if item.strip()}

    def oauth_scopes(self) -> set[str]:
        return {item.strip() for item in self.oauth_default_scopes.split() if item.strip()}

    def oauth_redirect_uri_prefixes(self) -> tuple[str, ...]:
        return tuple(item.strip() for item in self.oauth_allowed_redirect_uri_prefixes.split(",") if item.strip())

    def effective_oauth_issuer(self) -> str:
        return (self.oauth_issuer_url or self.public_base_url).rstrip("/")

    model_config = SettingsConfigDict(env_prefix="CODEX_BRIDGE_", env_file=".env", extra="ignore")


Settings.model_rebuild()
settings = Settings()
