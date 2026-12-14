# Control session Gateway release

This release keeps `public_base_url` unchanged for OAuth and uses the optional
`CODEX_BRIDGE_CONTROL_ORIGIN_URL` setting only for the browser Control origin.
The value must be an absolute `http`/`https` origin with no credentials, path,
query or fragment. `Origin` and `Referer` are accepted only when their
scheme/host/port exactly match that value; when it is unset, the validated
`public_base_url` is the fallback. Arbitrary `Host` and `X-Forwarded-Host` are
never consulted.

The login-form CSRF cookie remains a 15-minute temporary credential. The
post-login CSRF cookie uses the Control session's absolute TTL (8 hours by
default), while the server still enforces the absolute session expiry and the
30-minute idle expiry. Navigation resolves the stored session without PBKDF2;
PBKDF2 is exercised once by the login itself. Logout revokes the server-side
session and removes both cookies.

## Canonical schema gate

The normal `ref-code-only` profile still rejects migrations, configuration and
dependency changes. The only schema profile is `schema-additive-0025`; it
accepts exactly `migrations/0025_control_sessions.sql` plus Gateway Python
changes and requires the base SHA, release SHA, every transferred-file hash,
the `schema_migrations` ledger, an exact-release remote preflight and an
exclusive-writer SQLite backup. It invokes the migration runner with:

```text
--only 0025_control_sessions.sql --require-only
```

Any other pending migration, drift, missing/invalid backup, wrong
configuration, unverified release evidence or health/readiness failure closes
the gate. The worker stops and starts only `codex-bridge-gateway`; it does not
restore the database during code rollback. If migration or pre-start fails, the
backup and database state remain available for inspection and the previous
compatible code is restored when safe.

The profile is prepared with `scripts/codexbridge_deploy.py --profile
schema-additive-0025`; the legacy staged-release scripts are not an alternative.
This worktree does not execute that profile against Frida.

The schema preflight reads the protected Gateway configuration and SQLite ledger
through the existing deploy authorization convention: `sudo -n` first, followed
only by an operator-provided stdin password when sudo explicitly requests one.
The bounded probe hashes files, checks health and uses SQLite read-only mode; it
does not stop, restart, migrate or create a persistent backup during `--check`.
Remote stderr and configuration/database contents are never included in the
preflight result; failures are reported locally by safe category.

## Required external validation handoff

After the Agent has a commit, the canonical check-only invocation is:

```text
python3 scripts/codexbridge_deploy.py \
  --target gateway --profile schema-additive-0025 \
  --ref <RELEASE_SHA> --from-ref 14fef6902578fc6b365b9fb6994ecdadf87496b4 \
  --check
```

The externally visible Control origin must be configured as the exact origin,
including port, for example:

```text
CODEX_BRIDGE_CONTROL_ORIGIN_URL=https://<control-host>:8443
```

The mandatory evidence collector is run only by an approved operator after the
check-only gate and commit are available; it must wrap the deterministic
validation and publish the sanitized receipt:

```text
python3 scripts/run_deploy_test_with_evidence.py \
  --feature control-session-release --target frida \
  --phase release-validation -- \
  pytest -q tests/unit/test_apply_migrations.py \
    tests/unit/test_canonical_gateway_deploy.py \
    tests/unit/test_schema_preflight.py
```

For a real release, the worker performs the exclusive-writer stop, SQLite
backup, migration, start and readiness sequence. On any failed post-change
gate, rollback must report `rollback=success` and `healthy=true`; a
`rollback=failed` receipt is a hard stop requiring inspection. The worker does
not restore the database during code rollback. Status is checked with:

```text
python3 scripts/codexbridge_deploy.py --target gateway --status <DEPLOY_ID>
```
