"""The migration runner, exercised against real throwaway databases.

The failure this guards against is not hypothetical: before this script existed,
`migrations/` had no runner at all, and `Base.metadata.create_all` — the only
schema bootstrap — issues `CREATE TABLE IF NOT EXISTS`, which never adds a
column to a table that already exists. Fresh installs got new columns; every
existing install did not, silently, until the first read.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "apply_migrations.py"


def run(db: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--database-url", f"sqlite:///{db}", *args],
        capture_output=True,
        text=True,
    )


def test_selective_migration_fails_closed_when_another_migration_is_pending(tmp_path: Path) -> None:
    db = tmp_path / "selective.db"
    result = run(db, "--only", "0025_control_sessions.sql", "--require-only")
    assert result.returncode == 2
    assert "other migrations are pending" in result.stderr


def test_selective_migration_rejects_unknown_name(tmp_path: Path) -> None:
    result = run(tmp_path / "selective.db", "--only", "9999_unknown.sql", "--require-only")
    assert result.returncode == 1
    assert "No such migration" in result.stderr


@pytest.fixture
def legacy_db(tmp_path: Path) -> Path:
    """A database as `create_all` would have left it before issue #12.

    `oauth_access_tokens` is here because 0003 alters it, and
    `oauth_authorization_codes` because 0004 does; a fixture that omits a table
    the migrations touch tests the runner against a schema no deployment has.
    Each carries a row for the same reason `tasks` does: what an ALTER does to
    existing data is the part worth asserting.
    """
    db = tmp_path / "legacy.db"
    connection = sqlite3.connect(db)
    connection.executescript(
        "create table tasks ("
        "  id varchar(128) primary key,"
        "  executor_id varchar(128) not null,"
        "  project_id varchar(128) not null,"
        "  instruction text not null,"
        "  mode varchar(64) not null,"
        "  state varchar(64) not null,"
        "  priority varchar(32) not null,"
        "  run_when_available boolean not null default 0,"
        "  expires_at timestamp with time zone not null,"
        "  timeout_seconds integer not null,"
        "  created_at timestamp with time zone not null,"
        "  requested_by_user_id varchar(255),"
        "  requested_by_email varchar(255),"
        "  started_at timestamp with time zone,"
        "  completed_at timestamp with time zone,"
        "  correlation_id varchar(128) not null,"
        "  last_error text,"
        "  command_json text,"
        "  session_id varchar(255),"
        "  result_json text,"
        "  approval_state varchar(64),"
        "  approval_reason text"
        ");"
        "insert into tasks ("
        "  id, executor_id, project_id, instruction, mode, state, priority,"
        "  run_when_available, expires_at, timeout_seconds, created_at,"
        "  requested_by_user_id, requested_by_email, started_at, completed_at,"
        "  correlation_id, last_error, command_json, session_id, result_json,"
        "  approval_state, approval_reason"
        ") values ("
        "  't-old', 'devel3', 'codexbridge', 'Inspect the durable mission',"
        "  'analyze', 'running', 'normal', 1, '2099-01-01 00:00:00', 60,"
        "  '2026-01-01 00:00:00', 'esteban', 'e@example.com',"
        "  '2026-01-01 00:01:00', null, 'corr-old', null, null, null,"
        "  null, null, null"
        ");"
        "create table oauth_access_tokens ("
        "  token_hash varchar(128) primary key,"
        "  client_id varchar(255) not null,"
        "  user_id varchar(255) not null,"
        "  user_email varchar(255) not null,"
        "  scopes_json text,"
        "  expires_at timestamp with time zone not null,"
        "  created_at timestamp with time zone not null"
        ");"
        "insert into oauth_access_tokens values "
        "  ('hash-old', 'chatgpt-codexbridge', 'esteban', 'e@example.com', '[]',"
        "   '2099-01-01 00:00:00', '2026-01-01 00:00:00');"
        "create table oauth_authorization_codes ("
        "  code_hash varchar(128) primary key,"
        "  client_id varchar(255) not null,"
        "  redirect_uri varchar(2048) not null,"
        "  user_id varchar(255) not null,"
        "  user_email varchar(255) not null,"
        "  scopes_json text,"
        "  code_challenge varchar(255) not null,"
        "  code_challenge_method varchar(32) not null,"
        "  expires_at timestamp with time zone not null,"
        "  consumed_at timestamp with time zone,"
        "  created_at timestamp with time zone not null"
        ");"
        "insert into oauth_authorization_codes values "
        "  ('code-old', 'chatgpt-codexbridge', 'https://chatgpt.com/cb', 'esteban',"
        "   'e@example.com', '[]', 'chal', 'S256', '2099-01-01 00:00:00', null,"
        "   '2026-01-01 00:00:00');"
        # `executors` and `projects` for the same reason the two OAuth tables
        # are here: 0009 alters the first and references the second, and a
        # fixture that omits a table a migration touches tests the runner
        # against a schema no deployment has. Both carry a row so the node
        # seeding 0009 performs has something real to seed from.
        "create table executors ("
        "  id varchar(128) primary key,"
        "  display_name varchar(255) not null,"
        "  enabled boolean not null default 1,"
        "  last_seen_at timestamp with time zone,"
        "  connected boolean not null default 0,"
        "  metadata_json text not null default '{}'"
        ");"
        "insert into executors (id, display_name) values ('devel3', 'devel3');"
        "create table projects ("
        "  id varchar(128) primary key,"
        "  name varchar(255) not null,"
        "  path varchar(2048) not null,"
        "  enabled boolean not null default 1,"
        "  config_json text not null default '{}'"
        ");"
        "insert into projects (id, name, path) values"
        "  ('codexbridge', 'CodexBridge', '/srv/projects/codexbridge');"
        # 0001 created this and 0011 indexes it. Every migration after the
        # adoption point runs against whatever `--mark-applied 0001_init.sql`
        # says is already there, so a table a later migration touches has to be
        # in this fixture or the runner is being tested against a schema no
        # adopted deployment has — the same reason the two OAuth tables above
        # are here. No row: 0011 adds an index, and what an index does to
        # existing data is nothing.
        "create table audit_events ("
        "  id integer primary key autoincrement,"
        "  entity_type varchar(64) not null,"
        "  entity_id varchar(128) not null,"
        "  event_type varchar(128) not null,"
        "  payload_json text not null,"
        "  created_at timestamp with time zone not null"
        ");"
    )
    connection.commit()
    connection.close()
    return db


def columns(db: Path, table: str) -> set[str]:
    return {row[1] for row in sqlite3.connect(db).execute(f"PRAGMA table_info({table})")}


def tables(db: Path) -> set[str]:
    return {row[0] for row in sqlite3.connect(db).execute("select name from sqlite_master where type='table'")}


def test_adopting_then_upgrading_adds_the_column_to_existing_rows(legacy_db: Path) -> None:
    assert "revision" not in columns(legacy_db, "tasks")

    adopted = run(legacy_db, "--mark-applied", "0001_init.sql")
    assert adopted.returncode == 0, adopted.stderr
    applied = run(legacy_db)
    assert applied.returncode == 0, applied.stderr

    assert "revision" in columns(legacy_db, "tasks")
    assert "idempotency_records" in tables(legacy_db)
    row = sqlite3.connect(legacy_db).execute("select id, state, revision from tasks").fetchone()
    assert row == ("t-old", "running", 1), "an existing row must get the default, not NULL"


def test_the_auth_migration_leaves_existing_tokens_usable(legacy_db: Path) -> None:
    """0003 adds revocation without revoking the installed base.

    `revoked_at` is what `store.get_oauth_access_token` refuses on. A default
    that filled it in — or a NOT NULL column with a sentinel — would sign out
    ChatGPT and the operator at the moment of the deploy, which is the one
    outcome a migration adding revocation must not have.
    """
    run(legacy_db, "--mark-applied", "0001_init.sql")
    applied = run(legacy_db)
    assert applied.returncode == 0, applied.stderr

    assert {"grant_id", "revoked_at"} <= columns(legacy_db, "oauth_access_tokens")
    assert "oauth_refresh_tokens" in tables(legacy_db)
    row = (
        sqlite3.connect(legacy_db)
        .execute("select token_hash, grant_id, revoked_at from oauth_access_tokens")
        .fetchone()
    )
    assert row == ("hash-old", None, None), "an existing token must survive the migration"


def test_the_operators_email_is_gone_from_every_credential_table(legacy_db: Path) -> None:
    """`security-standards.md` §2 names e-mail, and the default database is in `~/Sync`.

    `store.issue_auth_grant` argued §2 in its own docstring while writing
    `user_email` into `oauth_access_tokens` and into `oauth_refresh_tokens` —
    the latter a table issue #4 created — and the test behind that argument
    asserted on `audit_events` alone. The reasoning retired the risk for the
    next reader while the field was still being written twice per sign-in.

    Every row already carries `user_id`, which is the key `users.json` is
    indexed by, so nothing is lost. The migration is what makes that true of
    databases that already exist rather than only of new ones.
    """
    run(legacy_db, "--mark-applied", "0001_init.sql")
    applied = run(legacy_db)
    assert applied.returncode == 0, applied.stderr

    for table in ("oauth_access_tokens", "oauth_authorization_codes", "oauth_refresh_tokens"):
        assert "user_email" not in columns(legacy_db, table), (
            f"{table} still stores the operator's e-mail in the clear"
        )

    # The rows themselves survive: this drops a column, it does not sign anyone
    # out or invalidate a code mid-flow.
    remaining = sqlite3.connect(legacy_db).execute(
        "select token_hash, user_id from oauth_access_tokens"
    ).fetchall()
    assert remaining == [("hash-old", "esteban")]


def test_reapplying_is_a_no_op(legacy_db: Path) -> None:
    run(legacy_db, "--mark-applied", "0001_init.sql")
    run(legacy_db)
    again = run(legacy_db)
    assert again.returncode == 0
    assert "Up to date" in again.stdout


def test_failure_names_the_way_forward(legacy_db: Path) -> None:
    """The operator arrives here from a startup message naming this command.

    `0001_init.sql` is Postgres-only (`generated always as identity`), so on the
    default SQLite engine the bare command fails. A bare traceback would be a
    dead end: the message has to name the adopt step.
    """
    result = run(legacy_db)
    assert result.returncode == 1
    assert "--mark-applied 0001_init.sql" in result.stderr
    # The ledger must not record a migration that did not run.
    assert "schema_migrations" in tables(legacy_db)
    recorded = sqlite3.connect(legacy_db).execute("select filename from schema_migrations").fetchall()
    assert recorded == []


def _write_migration(tmp_path: Path, name: str, body: str) -> Path:
    """A migration in a throwaway `migrations/` the script is pointed at.

    The script resolves `migrations/` relative to its own location, so the copy
    is what lets a test give it a file the repository does not contain. Copying
    the script rather than editing the repository's one is the point.
    """
    root = tmp_path / "runner"
    (root / "migrations").mkdir(parents=True, exist_ok=True)
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "apply_migrations.py").write_text(
        SCRIPT.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (root / "migrations" / name).write_text(body, encoding="utf-8")
    return root / "scripts" / "apply_migrations.py"


def run_script(script: Path, db: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(script), "--database-url", f"sqlite:///{db}", *args],
        capture_output=True,
        text=True,
    )


def test_a_semicolon_in_a_comment_is_not_a_statement(tmp_path: Path) -> None:
    """The failure `migrations/0003_mobile_auth.sql` hit the day it was written.

    The splitter cut on `;` and stripped comment lines from each chunk
    afterwards, so prose containing a semicolon was cut in half and its tail
    handed to the database: `OperationalError: near "like": syntax error`. What
    shipped as the fix was a note in the migration asking future authors not to
    write semicolons in comments — a guard at the caller, where every future
    migration is a caller (`design-standards.md` §3, `AGENTS.md` §3).
    """
    script = _write_migration(
        tmp_path,
        "0001_prose.sql",
        "-- A migration whose prose contains a semicolon; like this one.\n"
        "create table demo (id integer primary key);\n",
    )
    db = tmp_path / "prose.db"

    result = run_script(script, db)

    assert result.returncode == 0, result.stderr
    assert "demo" in {row[0] for row in sqlite3.connect(db).execute(
        "select name from sqlite_master where type='table'"
    )}


def test_a_half_applied_migration_is_not_reported_as_untouched(tmp_path: Path) -> None:
    """The runner must not tell the operator the database is clean when it is not.

    pysqlite autocommits DDL, so "one transaction per migration" does not hold
    on the default engine: the ALTERs before the failure are committed and only
    the ledger row rolls back. The message used to say "Nothing was committed
    for this file" regardless, and offered `--mark-applied` in the same breath —
    which would record a half-applied file as complete.
    """
    script = _write_migration(
        tmp_path,
        "0001_partial.sql",
        "alter table demo add column first_col varchar(16);\n"
        "this is not sql;\n",
    )
    db = tmp_path / "partial.db"
    sqlite3.connect(db).executescript("create table demo (id integer primary key);")

    result = run_script(script, db)

    assert result.returncode == 1
    columns_now = [row[1] for row in sqlite3.connect(db).execute("pragma table_info(demo)")]
    assert "first_col" in columns_now, "precondition: the first ALTER is committed"

    assert "Nothing was committed for" not in result.stderr, (
        "the runner claimed the database was untouched while a committed ALTER "
        f"is visible on it: {result.stderr}"
    )
    assert "PARTIALLY APPLIED" in result.stderr
    assert "1 statement(s) ran before the failure" in result.stderr


def test_dry_run_changes_nothing(legacy_db: Path) -> None:
    run(legacy_db, "--mark-applied", "0001_init.sql")
    result = run(legacy_db, "--dry-run")
    assert result.returncode == 0
    assert "pending: 0002_api_foundation.sql" in result.stdout
    assert "revision" not in columns(legacy_db, "tasks")


def test_unknown_migration_name_is_refused(legacy_db: Path) -> None:
    result = run(legacy_db, "--mark-applied", "9999_not_a_file.sql")
    assert result.returncode == 1
    assert "No such migration" in result.stderr


def test_engine_and_delivery_columns_default_existing_rows_to_codex(legacy_db: Path) -> None:
    """0008: an existing row must read back as what it always was -- a plain

    `codex exec` task -- not as a null engine that `RunnerPool.for_engine`
    then has to special-case.
    """
    adopted = run(legacy_db, "--mark-applied", "0001_init.sql")
    assert adopted.returncode == 0, adopted.stderr
    applied = run(legacy_db)
    assert applied.returncode == 0, applied.stderr

    assert {"engine", "issue_ref", "delivery_json", "delivery_result_json"} <= columns(legacy_db, "tasks")
    row = sqlite3.connect(legacy_db).execute(
        "select engine, issue_ref, delivery_json, delivery_result_json from tasks where id = 't-old'"
    ).fetchone()
    assert row == ("codex", None, None, None)


def test_control_plane_seeds_one_node_per_existing_executor(legacy_db: Path) -> None:
    """0009: an existing deployment must come up with its fleet already

    described. Issue #73 makes the Bridge Node a first-class entity, but every
    database that predates it already knows which machines exist -- they are
    its `executors` rows. Seeding from them means no operator has to hand-write
    a fleet that the system can derive, and `executors.node_id` is never null
    in practice even though the column is nullable (nullable only so the ALTER
    stays portable).
    """
    adopted = run(legacy_db, "--mark-applied", "0001_init.sql")
    assert adopted.returncode == 0, adopted.stderr
    applied = run(legacy_db)
    assert applied.returncode == 0, applied.stderr

    assert {
        "nodes",
        "workspace_bindings",
        "scm_associations",
        "project_authorizations",
        "discovered_resources",
    } <= tables(legacy_db)

    connection = sqlite3.connect(legacy_db)
    assert connection.execute("select id, display_name from nodes").fetchall() == [("devel3", "devel3")]
    assert connection.execute("select id, node_id from executors").fetchall() == [("devel3", "devel3")]


def test_control_plane_grants_nothing_by_existing_alone(legacy_db: Path) -> None:
    """0009 must create the authorization plane EMPTY.

    Issue #73: "Discovery is not authorization." The mirror of that rule at
    migration time is that adopting the new schema cannot, by itself, hand any
    node a capability over any project -- not even over the projects it was
    already allowed to run, whose access keeps flowing through the pre-existing
    `allowed_projects` path until an authorization is granted deliberately.
    A migration that pre-filled this table "to preserve behaviour" would be
    inventing grants nobody made.
    """
    run(legacy_db, "--mark-applied", "0001_init.sql")
    applied = run(legacy_db)
    assert applied.returncode == 0, applied.stderr

    connection = sqlite3.connect(legacy_db)
    assert connection.execute("select count(*) from project_authorizations").fetchone() == (0,)
    assert connection.execute("select count(*) from discovered_resources").fetchone() == (0,)
    assert connection.execute("select count(*) from workspace_bindings").fetchone() == (0,)


def test_control_sessions_migration_preserves_existing_data_and_is_idempotent(legacy_db: Path) -> None:
    """0025 adds the browser-session store without rewriting the adopted base."""
    adopted = run(legacy_db, "--mark-applied", "0001_init.sql")
    assert adopted.returncode == 0, adopted.stderr
    applied = run(legacy_db)
    assert applied.returncode == 0, applied.stderr

    connection = sqlite3.connect(legacy_db)
    assert "control_sessions" in tables(legacy_db)
    assert connection.execute("select id, state from tasks where id = 't-old'").fetchone() == (
        "t-old",
        "running",
    )
    connection.execute(
        "insert into control_sessions "
        "(token_hash, user_id, created_at, last_seen_at, expires_at) "
        "values (?, ?, ?, ?, ?)",
        ("session-hash", "esteban", "2026-01-01", "2026-01-01", "2099-01-01"),
    )
    connection.commit()
    connection.close()

    again = run(legacy_db)
    assert again.returncode == 0, again.stderr
    connection = sqlite3.connect(legacy_db)
    assert connection.execute(
        "select token_hash, user_id from control_sessions"
    ).fetchall() == [("session-hash", "esteban")]
    assert connection.execute("select count(*) from tasks where id = 't-old'").fetchone() == (1,)
    connection.close()


def test_durable_mission_migration_backfills_existing_tasks(legacy_db: Path) -> None:
    """0017 turns pre-Mission tasks into durable Mission aggregates.

    This is the release-blocking path issue #43 needs: an existing database
    cannot rely on `Base.metadata.create_all`, because that would create the
    new tables without backfilling the old task rows or recording the migration.
    """
    run(legacy_db, "--mark-applied", "0001_init.sql")
    applied = run(legacy_db)
    assert applied.returncode == 0, applied.stderr

    assert {"missions", "mission_attempts", "mission_events"} <= tables(legacy_db)
    assert "mission_id" in columns(legacy_db, "tasks")

    connection = sqlite3.connect(legacy_db)
    mission = connection.execute(
        "select id, project_id, objective, requested_mode, state, active_task_id, "
        "selected_executor_id, selected_engine, revision from missions"
    ).fetchone()
    assert mission == (
        "t-old",
        "codexbridge",
        "Inspect the durable mission",
        "analyze",
        "running",
        "t-old",
        "devel3",
        "codex",
        1,
    )
    assert connection.execute("select mission_id from tasks where id = 't-old'").fetchone() == ("t-old",)
    assert connection.execute(
        "select mission_id, task_id, attempt_number, reason from mission_attempts"
    ).fetchall() == [("t-old", "t-old", 1, "backfill")]
    assert connection.execute(
        "select event_type, state, task_id from mission_events order by created_at, id"
    ).fetchall() == [
        ("mission.created", "running", "t-old"),
        ("mission.attempt_created", "running", "t-old"),
    ]


def test_durable_mission_migration_keeps_timeline_append_only_order(legacy_db: Path) -> None:
    """0017 writes material events once; a no-op rerun must not duplicate them."""
    run(legacy_db, "--mark-applied", "0001_init.sql")
    first = run(legacy_db)
    assert first.returncode == 0, first.stderr
    second = run(legacy_db)
    assert second.returncode == 0, second.stderr

    connection = sqlite3.connect(legacy_db)
    assert connection.execute("select count(*) from mission_events").fetchone() == (2,)
    rows = connection.execute(
        "select event_type from mission_events where mission_id = 't-old' order by created_at, id"
    ).fetchall()
    assert rows == [("mission.created",), ("mission.attempt_created",)]


def test_control_plane_refuses_a_database_without_executors_before_touching_it(tmp_path: Path) -> None:
    """A wrong database must be left untouched, not half-migrated.

    SQLite does not roll back DDL, so a migration that creates five tables and
    only then discovers the table it must ALTER is missing leaves the file
    PARTIALLY APPLIED -- the state the runner's own error text warns about at
    length. 0009 therefore puts its `alter table executors` first. This test
    pins that ordering: without it the assertion below finds `nodes` already
    created.
    """
    db = tmp_path / "wrong.db"
    sqlite3.connect(db).executescript("create table unrelated (id integer primary key);")

    # Every earlier migration is marked applied so 0009 is the one that
    # actually runs. Without this the runner stops at 0002 (no `tasks` table)
    # and never reaches the file under test -- which would make this test pass
    # for the wrong reason.
    for name in sorted(path.name for path in (REPO_ROOT / "migrations").glob("*.sql")):
        if name == "0009_control_plane.sql":
            break
        run(db, "--mark-applied", name)
    result = run(db)

    assert result.returncode != 0
    assert "no such table: executors" in (result.stdout + result.stderr)
    assert "nodes" not in tables(db)
