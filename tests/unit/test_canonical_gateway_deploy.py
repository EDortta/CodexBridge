"""Canonical gateway deploy: deterministic tests, no SSH or live service changes."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from scripts import deploy_gateway as client
from scripts import codexbridge_deploy as canonical
from scripts import gateway_deploy_worker as worker


def checksum(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def simulated(tmp_path, monkeypatch):
    base = tmp_path / "home" / "esteban" / "codexbridge-staging"
    stage = base / "gw-20261127T150000Z-1234abcd"
    stage.mkdir(parents=True)
    root = tmp_path / "opt" / "codex-bridge"
    (root / "gateway/app/services").mkdir(parents=True)
    (root / "migrations").mkdir(parents=True)
    backups = tmp_path / "backups"
    backups.mkdir()
    old = (b"variable = 1\n", b"variable = 2\n")
    new = (b"variable = 3\n", b"variable = 4\n")
    paths = ("gateway/app/services/agent_hub.py", "gateway/app/services/store.py")
    files = []
    for name, previous, desired in zip(paths, old, new):
        target = root / name
        target.write_bytes(previous)
        staged = stage / name
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(desired)
        files.append({
            "path": name,
            "previous_sha256": checksum(previous),
            "target_sha256": checksum(desired),
        })
    (stage / "manifest.json").write_text(json.dumps({
        "schema": 1, "target": "frida", "profile": "code-only",
        "commit": "abc", "files": files,
    }))
    monkeypatch.setattr(worker, "DEST", root)
    monkeypatch.setattr(worker, "BACKUPS", backups)
    # Worker validates against a fixed trusted frida staging root.
    # Mock Path.resolve only for the allowlist literal in this test:
    original = Path.resolve
    def relocated(self, *args, **kwargs):
        if str(self) == "/home/esteban/codexbridge-staging":
            return original(base, *args, **kwargs)
        return original(self, *args, **kwargs)
    monkeypatch.setattr(Path, "resolve", relocated)
    monkeypatch.setattr(worker.os, "chown", lambda *_args: None)
    monkeypatch.setattr(worker, "health", lambda: True)
    return stage, root, backups, files, old, new


def test_worker_deploy_and_idempotency(simulated, monkeypatch):
    stage, root, backups, files, old, new = simulated
    monkeypatch.setattr(worker, "restart", lambda: True)
    monkeypatch.setattr(worker, "ready", lambda *a: True)
    result = worker.apply(stage)
    assert result["status"] == "deployed"
    assert result["healthy"] is True
    assert (backups / stage.name / files[0]["path"]).read_bytes() == old[0]
    assert worker.apply(stage)["status"] == "already_current"


def test_schema_migration_runs_after_staged_migration_is_installed(tmp_path, monkeypatch):
    stage = tmp_path / "stage" / "gw-20261127T150000Z-1234abcd"
    stage.mkdir(parents=True)
    root = tmp_path / "root"
    (root / "gateway/app/services").mkdir(parents=True)
    backups = tmp_path / "backups"
    backups.mkdir()
    gateway_name = "gateway/app/services/store.py"
    migration_name = "migrations/0025_control_sessions.sql"
    old_gateway = b"old\n"
    new_gateway = b"new\n"
    migration = b"create table control_sessions;\n"
    (root / gateway_name).write_bytes(old_gateway)
    (stage / gateway_name).parent.mkdir(parents=True)
    (stage / gateway_name).write_bytes(new_gateway)
    (stage / migration_name).parent.mkdir(parents=True)
    (stage / migration_name).write_bytes(migration)
    files = [
        {"path": gateway_name, "previous_sha256": checksum(old_gateway),
         "target_sha256": checksum(new_gateway)},
        {"path": migration_name, "operation": "create", "previous_sha256": None,
         "target_sha256": checksum(migration)},
    ]
    (stage / "manifest.json").write_text(json.dumps({
        "schema": 1, "target": "frida", "profile": worker.SCHEMA_PROFILE,
        "commit": "abc", "files": files,
        "runtime_sha256": {gateway_name: checksum(new_gateway)},
        "base_commit": "a" * 40, "release_commit": "b" * 40,
        "migration": migration_name, "schema_ledger": "schema_migrations",
        "database_backup": "sqlite-online-backup-after-gateway-stop",
        "remote_preflight": "exact-release-hashes+health+schema-ledger+exclusive-writer",
    }))
    monkeypatch.setattr(worker, "DEST", root)
    monkeypatch.setattr(worker, "BACKUPS", backups)
    monkeypatch.setattr(worker, "validate", lambda _stage: (files, "abc"))
    monkeypatch.setattr(worker, "health", lambda: True)
    monkeypatch.setattr(worker, "ready", lambda *args: True)
    monkeypatch.setattr(worker, "stop_gateway", lambda: True)
    monkeypatch.setattr(worker, "start_gateway", lambda: True)
    monkeypatch.setattr(worker, "backup_database", lambda _path: None)
    installed = []

    def fake_install(source, destination, _marker, *, create=False):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(source.read_bytes())
        installed.append(destination.relative_to(root).as_posix())

    monkeypatch.setattr(worker, "install", fake_install)

    def assert_migration_is_installed(_stage):
        assert (root / migration_name).is_file()

    monkeypatch.setattr(worker, "apply_control_migration", assert_migration_is_installed)
    receipt = worker.apply(stage)
    assert receipt["status"] == "deployed"
    assert installed == [gateway_name, migration_name]


def test_migration_runner_does_not_traverse_private_operator_stage(tmp_path, monkeypatch):
    stage = tmp_path / "operator-private"
    (stage / "scripts").mkdir(parents=True)
    stage.chmod(0o700)
    runner = stage / "scripts/apply_migrations.py"
    runner.write_text("print('migration runner')\n")
    root = tmp_path / "installed"
    (root / "migrations").mkdir(parents=True)
    (root / ".venv/bin").mkdir(parents=True)
    (root / ".venv/bin/python").symlink_to(sys.executable)
    selected = root / worker.CONTROL_MIGRATION
    selected.write_text("create table control_sessions (id integer);\n")
    (root / "migrations/0001_init.sql").write_text("-- already applied\n")
    database = tmp_path / "database.sqlite3"
    database.touch()
    uid, gid = database.stat().st_uid, database.stat().st_gid
    (stage / "manifest.json").write_text(json.dumps({
        "migration_runner_sha256": checksum(runner.read_bytes()),
        "files": [{"path": worker.CONTROL_MIGRATION,
                   "target_sha256": checksum(selected.read_bytes())}],
    }))
    monkeypatch.setattr(worker, "DEST", root)
    monkeypatch.setattr(worker, "database_path", lambda: database)
    monkeypatch.setattr(worker.os, "geteuid", lambda: 0)
    ownership = {}
    monkeypatch.setattr(worker.os, "chown",
                        lambda path, owner, group: ownership.update({path: (owner, group)}))
    visited = []

    def inspect_run(argv, **kwargs):
        workspace = kwargs["cwd"]
        visited.append(workspace)
        copied_runner = Path(argv[1])
        assert copied_runner == workspace / "scripts/apply_migrations.py"
        assert stage not in copied_runner.parents
        assert copied_runner.read_bytes() == runner.read_bytes()
        assert {p.name for p in (workspace / "migrations").glob("*.sql")} == {
            "0001_init.sql", "0025_control_sessions.sql",
        }
        assert kwargs["user"] == uid
        assert kwargs["group"] == gid
        assert kwargs["extra_groups"] == []
        assert argv[-3:] == ["--only", "0025_control_sessions.sql", "--require-only"]
        for path in (workspace, workspace / "scripts", workspace / "migrations"):
            assert path.stat().st_mode & 0o777 == 0o750
            assert ownership[path] == (-1, gid)
        for path in (copied_runner, *list((workspace / "migrations").glob("*.sql"))):
            assert path.stat().st_mode & 0o777 == 0o640
            assert ownership[path] == (-1, gid)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(worker.subprocess, "run", inspect_run)
    worker.apply_control_migration(stage)
    assert len(visited) == 1 and not visited[0].exists()
    assert stage.stat().st_mode & 0o777 == 0o700


def test_schema_bundle_is_real_end_to_end_with_sqlite_and_runner(tmp_path, monkeypatch):
    """The schema profile exercises the real manifest, SQL and runner together."""
    stage = tmp_path / "home" / "esteban" / "codexbridge-staging" / "gw-20261216T160950Z-2aec819c"
    stage.mkdir(parents=True)
    root = tmp_path / "opt" / "codex-bridge"
    (root / "gateway/app/services").mkdir(parents=True)
    (root / "migrations").mkdir(parents=True)
    (root / ".venv/bin").mkdir(parents=True)
    (root / ".venv/bin/python").symlink_to(sys.executable)
    backups = tmp_path / "backups"
    backups.mkdir()
    database = tmp_path / "gateway.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(
        "create table schema_migrations (filename varchar(255) primary key, applied_at timestamp not null);"
        "insert into schema_migrations values ('0001_init.sql', '2026-01-01');"
        "create table legacy_data (id integer primary key, value text);"
        "insert into legacy_data values (1, 'preserved');"
    )
    connection.commit()
    connection.close()

    gateway_name = "gateway/app/services/store.py"
    old_gateway = b"value = 1\n"
    new_gateway = b"value = 2\n"
    migration_name = "migrations/0025_control_sessions.sql"
    runner_name = "scripts/apply_migrations.py"
    (root / gateway_name).write_bytes(old_gateway)
    (stage / gateway_name).parent.mkdir(parents=True)
    (stage / gateway_name).write_bytes(new_gateway)
    (stage / migration_name).parent.mkdir(parents=True)
    (stage / migration_name).write_bytes((Path(__file__).parents[2] / migration_name).read_bytes())
    (stage / runner_name).parent.mkdir(parents=True)
    (stage / runner_name).write_bytes((Path(__file__).parents[2] / runner_name).read_bytes())
    files = [
        {"path": gateway_name, "previous_sha256": checksum(old_gateway),
         "target_sha256": checksum(new_gateway)},
        {"path": migration_name, "operation": "create", "previous_sha256": None,
         "target_sha256": checksum((stage / migration_name).read_bytes())},
    ]
    (stage / "manifest.json").write_text(json.dumps({
        "schema": 1, "target": "frida", "profile": worker.SCHEMA_PROFILE,
        "commit": "c" * 40, "files": files,
        "runtime_sha256": {gateway_name: checksum(new_gateway)},
        "base_commit": "a" * 40, "release_commit": "b" * 40,
        "migration": migration_name, "schema_ledger": "schema_migrations",
        "database_backup": "sqlite-online-backup-after-gateway-stop",
        "remote_preflight": "exact-release-hashes+health+schema-ledger+exclusive-writer",
        "migration_runner": runner_name,
        "migration_runner_sha256": checksum((stage / runner_name).read_bytes()),
    }))

    original_resolve = Path.resolve
    def relocated(path, *args, **kwargs):
        if str(path) == "/home/esteban/codexbridge-staging":
            return original_resolve(stage.parent, *args, **kwargs)
        return original_resolve(path, *args, **kwargs)

    events = []
    monkeypatch.setattr(Path, "resolve", relocated)
    monkeypatch.setattr(worker, "DEST", root)
    monkeypatch.setattr(worker, "BACKUPS", backups)
    monkeypatch.setattr(worker, "database_path", lambda: database)
    monkeypatch.setattr(worker, "health", lambda: True)
    monkeypatch.setattr(worker, "ready", lambda *args: True)
    monkeypatch.setattr(worker, "stop_gateway", lambda: events.append("stop") or True)
    monkeypatch.setattr(worker, "start_gateway", lambda: events.append("start") or True)

    receipt = worker.apply(stage)
    assert receipt == {
        "id": stage.name, "status": "deployed", "reason": "none",
        "rollback": "not_needed", "healthy": True,
    }
    assert events == ["stop", "start"]
    connection = sqlite3.connect(database)
    assert connection.execute("select value from legacy_data").fetchone() == ("preserved",)
    assert connection.execute("select count(*) from control_sessions").fetchone() == (0,)
    assert {row[1] for row in connection.execute("pragma index_list(control_sessions)")} >= {
        "control_sessions_user_id_idx", "control_sessions_expires_at_idx",
    }
    assert connection.execute(
        "select filename from schema_migrations where filename = '0025_control_sessions.sql'"
    ).fetchall() == [("0025_control_sessions.sql",)]
    assert connection.execute("pragma integrity_check").fetchone() == ("ok",)
    connection.close()
    assert checksum((root / gateway_name).read_bytes()) == checksum(new_gateway)
    backup = backups / stage.name / "database.sqlite3"
    assert sqlite3.connect(backup).execute("pragma integrity_check").fetchone() == ("ok",)
    assert sqlite3.connect(backup).execute(
        "select name from sqlite_master where type = 'table' and name = 'control_sessions'"
    ).fetchone() is None


def test_worker_rolls_back_after_failed_health(simulated, monkeypatch):
    stage, root, backups, files, old, new = simulated
    monkeypatch.setattr(worker, "restart", lambda: True)
    calls = iter([False, True])
    monkeypatch.setattr(worker, "ready", lambda *a: next(calls))
    monkeypatch.setattr(worker, "journal_local", lambda *_a: None)
    receipt = worker.apply(stage)
    assert receipt["status"] == "failed"
    assert receipt["rollback"] == "success"
    assert [ (root / item["path"]).read_bytes() for item in files ] == list(old)


def test_worker_detects_rollback_failure(simulated, monkeypatch):
    stage, root, backups, files, old, new = simulated
    monkeypatch.setattr(worker, "restart", lambda: True)
    monkeypatch.setattr(worker, "ready", lambda *a: False)
    monkeypatch.setattr(worker, "journal_local", lambda *_a: None)
    receipt = worker.apply(stage)
    assert receipt["status"] == "failed"
    assert receipt["rollback"] == "failed"
    assert receipt["reason"] == "rollback_failed"


def test_unknown_baseline_never_restarts(simulated, monkeypatch):
    stage, root, backups, files, old, new = simulated
    (root / files[0]["path"]).write_bytes(b"unknown")
    touched = []
    monkeypatch.setattr(worker, "restart", lambda: touched.append(True))
    assert worker.apply(stage)["reason"] == "baseline_unknown"
    assert not touched


def test_manifest_tamper_never_restarts(simulated, monkeypatch):
    stage, root, backups, files, old, new = simulated
    (stage / files[1]["path"]).write_bytes(b"tampered")
    touched = []
    monkeypatch.setattr(worker, "restart", lambda: touched.append(True))
    assert worker.apply(stage)["reason"] == "invalid_manifest"
    assert not touched


def test_local_ids_and_resume_reference(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "JOBS", tmp_path)
    record = {
        "id": "gw-20261127T150000Z-1234abcd", "state": "remote_started",
        "branch": "development", "commit": "a" * 40, "files": [],
    }
    client.save(record)
    assert client.load(record["id"]) == record
    with pytest.raises(ValueError):
        client.file_path("../../secrets")


def test_schema_additive_published_receipt_is_code_only_baseline(tmp_path, monkeypatch):
    schema = {
        "id": "gw-20261216T160950Z-2aec819c",
        "release_profile": canonical.SCHEMA_PROFILE,
        "state": "success",
        "evidence": "published",
        "source_commit": "a" * 40,
    }
    (tmp_path / (schema["id"] + ".json")).write_text(json.dumps(schema))
    assert canonical.last_base(SimpleNamespace(JOBS=tmp_path)) == schema["source_commit"]


def test_receipt_rejects_untrusted_values(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "JOBS", tmp_path)
    job = {"id": "gw-20261127T150000Z-1234abcd"}
    local = tmp_path / job["id"]
    local.mkdir()
    receipt = local / "result.json"
    monkeypatch.setattr(client, "run", lambda *_a, **_kw: SimpleNamespace(returncode=0))
    receipt.write_text(json.dumps({
        "id": job["id"], "status": "deployed", "reason": "none",
        "rollback": "not_needed", "healthy": True,
    }))
    assert client.fetch_receipt(job)["status"] == "deployed"
    receipt.write_text(json.dumps({
        "id": job["id"], "status": "deployed",
        "reason": "/private/path", "rollback": "not_needed", "healthy": True,
    }))
    with pytest.raises(ValueError):
        client.fetch_receipt(job)


def test_disconnected_remote_is_not_relaunched(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "JOBS", tmp_path)
    job = {
        "id": "gw-20261127T150000Z-1234abcd",
        "state": "remote_started", "branch": "development",
        "commit": "b" * 40, "files": [], "evidence": "pending",
    }
    client.save(job)
    monkeypatch.setattr(client, "fetch_receipt", lambda *_a: None)
    assert client.reconcile(job) == 3
    assert client.load(job["id"])["state"] == "remote_pending_or_unreachable"


def test_publish_failure_not_misreported_as_success(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "JOBS", tmp_path)
    job = {
        "id": "gw-20261127T150000Z-1234abcd", "state": "remote_started",
        "branch": "development", "commit": "b" * 40, "files": [],
    }
    client.save(job)
    monkeypatch.setattr(client, "fetch_receipt", lambda *_a: {
        "id": job["id"], "status": "deployed", "rollback": "not_needed",
        "healthy": True, "reason": "none",
    })
    monkeypatch.setattr(client, "publish", lambda *_a: False)
    assert client.reconcile(job) == 1
    assert client.load(job["id"])["state"] == "success"
    assert client.load(job["id"])["evidence"] == "pending"
