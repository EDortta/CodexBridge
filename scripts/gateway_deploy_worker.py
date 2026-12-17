#!/usr/bin/env python3
"""Root worker started by systemd-run, never attached to the operator console.

A nonterminal failed receipt is not evidence of a healthy service. Logs remain
local on frida, and only bounded sanitized outcome fields travel to devel3.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import tempfile
import sys
import time
import urllib.request
import sqlite3
from urllib.parse import unquote

DEST = Path("/opt/codex-bridge")
BACKUPS = Path("/var/backups/codexbridge")
SCHEMA_PROFILE = "schema-additive-0025"
CONTROL_MIGRATION = "migrations/0025_control_sessions.sql"
IDENT = re.compile(r"^gw-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}$")
HEX = re.compile(r"^[a-f0-9]{64}$")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def active() -> bool:
    return subprocess.run(
        ["systemctl", "is-active", "--quiet", "codex-bridge-gateway"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False
    ).returncode == 0


def health() -> bool:
    if not active():
        return False
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:18080/health", timeout=3
        ) as response:
            return response.status == 200 and json.load(response).get("status") == "ok"
    except (OSError, ValueError):
        return False


def ready(seconds: int = 75) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        if health():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(2)


def restart() -> bool:
    try:
        return subprocess.run(
            ["systemctl", "restart", "codex-bridge-gateway"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=35, check=False,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def stop_gateway() -> bool:
    try:
        return subprocess.run(["systemctl", "stop", "codex-bridge-gateway"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=35, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def start_gateway() -> bool:
    try:
        return subprocess.run(["systemctl", "start", "codex-bridge-gateway"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=35, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def database_path() -> Path:
    env = Path("/etc/codex-bridge/env")
    value = next((line.split("=", 1)[1].strip() for line in env.read_text().splitlines()
                  if line.startswith("CODEX_BRIDGE_DATABASE_URL=")), "")
    if not value.startswith("sqlite"):
        raise ValueError("unsupported_database")
    raw = value.split("///", 1)[-1]
    if not raw.startswith("/"):
        raise ValueError("database_not_absolute")
    path = Path(unquote(raw))
    if not path.is_file() or path.is_symlink():
        raise ValueError("database_missing")
    return path


def backup_database(destination: Path) -> None:
    source_path = database_path()
    source = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True, timeout=5)
    target = sqlite3.connect(destination, timeout=5)
    try:
        if source.execute("pragma quick_check").fetchone()[0] != "ok":
            raise ValueError("database_integrity_failed")
        source.backup(target, pages=256, sleep=0.1)
        if target.execute("pragma integrity_check").fetchone()[0] != "ok":
            raise ValueError("backup_integrity_failed")
    finally:
        target.close()
        source.close()


def apply_control_migration(stage: Path) -> None:
    runner = stage / "scripts/apply_migrations.py"
    interpreter = DEST / ".venv/bin/python"
    if runner.is_symlink() or not runner.is_file():
        raise RuntimeError("migration_runner_missing")
    if (not interpreter.is_file() or interpreter.parent != DEST / ".venv/bin"):
        raise RuntimeError("migration_environment_missing")

    # The SSH staging directory is private (0700) to the deploy operator.
    # Never relax its permissions or execute the migration as that operator.
    # Give the DB owner read/traverse access to a root-controlled copy instead.
    manifest = json.loads((stage / "manifest.json").read_text())
    runner_bytes = runner.read_bytes()
    if hashlib.sha256(runner_bytes).hexdigest() != manifest["migration_runner_sha256"]:
        raise RuntimeError("source_mismatch")
    migration_sha = next(entry["target_sha256"] for entry in manifest["files"]
                         if entry["path"] == CONTROL_MIGRATION)
    inventory = DEST / "migrations"
    if inventory.is_symlink() or not inventory.is_dir():
        raise RuntimeError("migration_runner_missing")

    db = database_path()
    metadata = db.stat()
    privileged = os.geteuid() == 0

    def protect(path: Path, mode: int) -> None:
        if privileged:
            os.chown(path, -1, metadata.st_gid)
        path.chmod(mode)

    with tempfile.TemporaryDirectory(prefix="codexbridge-migrate-", dir="/tmp") as scratch:
        workspace = Path(scratch)
        scripts = workspace / "scripts"
        migrations = workspace / "migrations"
        protect(workspace, 0o750)
        for directory in (scripts, migrations):
            directory.mkdir(mode=0o700)
            protect(directory, 0o750)
        local_runner = scripts / runner.name
        local_runner.write_bytes(runner_bytes)
        protect(local_runner, 0o640)

        # Use the installed, complete inventory so --require-only also checks
        # for pending older migrations, not merely the staged 0025 SQL file.
        for source in sorted(inventory.glob("*.sql")):
            if source.is_symlink() or not source.is_file():
                raise RuntimeError("source_mismatch")
            raw = source.read_bytes()
            if source.name == Path(CONTROL_MIGRATION).name:
                if hashlib.sha256(raw).hexdigest() != migration_sha:
                    raise RuntimeError("source_mismatch")
            target = migrations / source.name
            target.write_bytes(raw)
            protect(target, 0o640)
        if not (workspace / CONTROL_MIGRATION).is_file():
            raise RuntimeError("migration_runner_missing")

        credentials = ({"user": metadata.st_uid, "group": metadata.st_gid,
                        "extra_groups": []} if privileged else {})
        result = subprocess.run(
            [str(interpreter), str(local_runner),
             "--database-url", "sqlite:///" + str(db),
             "--only", "0025_control_sessions.sql", "--require-only"],
            cwd=workspace, capture_output=True, text=True, timeout=60,
            check=False, **credentials,
        )
    if result.returncode != 0:
        # Keep diagnostic details local and private, never in the receipt.
        try:
            log = BACKUPS / stage.name / "migration-local-only.log"
            log.write_text((result.stdout + "\n" + result.stderr)[-16000:])
            log.chmod(0o600)
        except OSError:
            pass
        raise RuntimeError("migration_failed")


def restore_database(source: Path) -> None:
    destination = database_path()
    metadata = destination.stat()
    source_db = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=5)
    target_db = sqlite3.connect(destination, timeout=5)
    try:
        if source_db.execute("pragma quick_check").fetchone()[0] != "ok":
            raise RuntimeError("backup_integrity_failed")
        source_db.backup(target_db, pages=256, sleep=0.1)
        if target_db.execute("pragma integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("database_restore_failed")
        os.chmod(destination, stat.S_IMODE(metadata.st_mode))
        os.chown(destination, metadata.st_uid, metadata.st_gid)
    finally:
        target_db.close()
        source_db.close()


def journal_local(backup: Path) -> None:
    try:
        output = subprocess.run(
            ["journalctl", "-u", "codex-bridge-gateway", "-n", "80", "--no-pager"],
            capture_output=True, timeout=15, check=False
        )
        path = backup / "gateway-journal-local-only.log"
        path.write_bytes(output.stdout[-60000:])
        path.chmod(0o600)
    except (OSError, subprocess.TimeoutExpired):
        pass


def validate(stage: Path) -> tuple[list[dict], str]:
    user = os.environ.get("SUDO_USER", "")
    # For systemd-run, SUDO_USER isn't forwarded; stage is validated by
    # approved system user home and strict prefix, not by arbitrary argv.
    allowed = Path("/home/esteban/codexbridge-staging").resolve(strict=True)
    stage = stage.resolve(strict=True)
    if stage.parent != allowed or not IDENT.fullmatch(stage.name):
        raise ValueError("invalid_stage")
    manifest_path = stage / "manifest.json"
    if manifest_path.is_symlink():
        raise ValueError("invalid_manifest")
    manifest = json.loads(manifest_path.read_text())
    profile = manifest.get("profile")
    if (manifest.get("schema") != 1 or profile not in ("code-only", "ref-code-only", SCHEMA_PROFILE)
            or manifest.get("target") != "frida"):
        raise ValueError("invalid_manifest")
    schema_profile = profile == SCHEMA_PROFILE
    generic = profile == "ref-code-only"
    if schema_profile:
        required = {"schema", "target", "profile", "commit", "files", "runtime_sha256",
                    "base_commit", "release_commit", "migration", "schema_ledger",
                    "database_backup", "remote_preflight", "migration_runner",
                    "migration_runner_sha256"}
        if set(manifest) != required or manifest["migration"] != CONTROL_MIGRATION:
            raise ValueError("invalid_manifest")
        if (not re.fullmatch(r"[0-9a-f]{40}", manifest["base_commit"])
                or not re.fullmatch(r"[0-9a-f]{40}", manifest["release_commit"])):
            raise ValueError("invalid_manifest")
        if manifest["schema_ledger"] != "schema_migrations" or manifest["database_backup"] != "sqlite-online-backup-after-gateway-stop":
            raise ValueError("invalid_manifest")
        if manifest["remote_preflight"] != "exact-release-hashes+health+schema-ledger+exclusive-writer":
            raise ValueError("invalid_manifest")
        if (manifest["migration_runner"] != "scripts/apply_migrations.py"
                or not HEX.fullmatch(manifest["migration_runner_sha256"])):
            raise ValueError("invalid_manifest")
    entries = manifest.get("files")
    if not isinstance(entries, list) or not entries or len(entries) > (500 if generic else 25):
        raise ValueError("invalid_manifest")
    names = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("invalid_manifest")
        operation = entry.get("operation", "replace")
        if operation == "create":
            if set(entry) != {"path", "operation", "previous_sha256", "target_sha256"} or entry["previous_sha256"] is not None:
                raise ValueError("invalid_manifest")
        elif operation == "replace":
            if set(entry) != {"path", "previous_sha256", "target_sha256"}:
                raise ValueError("invalid_manifest")
        else:
            raise ValueError("invalid_manifest")
        name = entry["path"]
        if (not isinstance(name, str) or name in names
                or (generic and not re.fullmatch(r"(?:gateway|shared)/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+\.py", name))
                or (schema_profile and name not in {CONTROL_MIGRATION} and
                    (not name.startswith("gateway/") or ".." in Path(name).parts))
                or (not generic and not schema_profile and
                    (not name.startswith("gateway/") or ".." in Path(name).parts))):
            raise ValueError("invalid_manifest")
        names.add(name)
        if (not isinstance(entry["target_sha256"], str) or not HEX.fullmatch(entry["target_sha256"])
                or (operation == "replace" and (
                    not isinstance(entry["previous_sha256"], str) or
                    not HEX.fullmatch(entry["previous_sha256"])))):
            raise ValueError("invalid_manifest")
        source = stage / name
        destination = DEST / name
        parent = destination.parent
        if (source.is_symlink() or not source.is_file() or
                parent.is_symlink() or not parent.is_dir() or
                parent.resolve(strict=True) != parent or destination.is_symlink()):
            raise ValueError("invalid_target")
        if operation == "create":
            if not generic and not schema_profile and name != "gateway/app/services/task_error_codes.py":
                raise ValueError("invalid_target")
            if schema_profile and name != CONTROL_MIGRATION:
                raise ValueError("invalid_target")
            if destination.exists() and (not generic or not destination.is_file()
                                         or digest(destination) != entry["target_sha256"]):
                raise ValueError("invalid_target")
        elif not destination.is_file():
            raise ValueError("invalid_target")
        if digest(source) != entry["target_sha256"]:
            raise ValueError("source_mismatch")
        if name.endswith(".py"):
            compile(source.read_bytes(), name, "exec")
    if schema_profile:
        runner = stage / manifest["migration_runner"]
        if (runner.is_symlink() or not runner.is_file()
                or digest(runner) != manifest["migration_runner_sha256"]):
            raise ValueError("source_mismatch")
        compile(runner.read_bytes(), manifest["migration_runner"], "exec")
    if generic:
        inventory = manifest.get("runtime_sha256")
        if (not isinstance(inventory, dict) or not inventory or len(inventory) > 2000
                or any(not re.fullmatch(r"(?:gateway|shared)/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+\.py", name)
                       or not isinstance(checksum, str) or not HEX.fullmatch(checksum)
                       for name, checksum in inventory.items())
                or any(inventory.get(e["path"]) != e["target_sha256"] for e in entries)):
            raise ValueError("invalid_manifest")
    if schema_profile and sum(e["path"] == CONTROL_MIGRATION for e in entries) != 1:
        raise ValueError("invalid_manifest")
    if schema_profile:
        inventory = manifest.get("runtime_sha256")
        if (not isinstance(inventory, dict) or not inventory
                or any(not isinstance(name, str) or not isinstance(checksum, str)
                       or not HEX.fullmatch(checksum)
                       for name, checksum in inventory.items())
                or any(inventory.get(e["path"]) != e["target_sha256"]
                       for e in entries if e["path"].startswith("gateway/"))):
            raise ValueError("invalid_manifest")
    return entries, manifest.get("commit", "")


def install(source: Path, destination: Path, marker: str, *, create: bool = False) -> None:
    previous = None if create else destination.stat()
    if create and (destination.exists() or destination.is_symlink()):
        raise RuntimeError("new_target_exists")
    temp = destination.with_name("." + destination.name + "." + marker + ".tmp")
    if temp.exists():
        raise RuntimeError("stale_temporary_file")
    with temp.open("xb") as handle:
        handle.write(source.read_bytes())
        handle.flush()
        os.fsync(handle.fileno())
    if create:
        owner = destination.parent.stat()
        os.chmod(temp, 0o644)
        os.chown(temp, owner.st_uid, owner.st_gid)
        # link is exclusive: it cannot overwrite a concurrent create.
        try:
            os.link(temp, destination, follow_symlinks=False)
        finally:
            temp.unlink()
    else:
        os.chmod(temp, stat.S_IMODE(previous.st_mode))
        os.chown(temp, previous.st_uid, previous.st_gid)
        os.replace(temp, destination)


def runtime_matches(inventory: dict, overrides: dict) -> bool:
    """Check the whole approved runtime, with changed paths at their baseline."""
    for name, wanted in inventory.items():
        path = DEST / name
        if path.is_symlink() or not path.parent.is_dir() or path.parent.resolve() != path.parent:
            return False
        expected = overrides.get(name, wanted)
        if expected is None:
            if path.exists():
                return False
        elif not path.is_file() or digest(path) != expected:
            return False
    return True


def apply(stage: Path) -> dict:
    ident = stage.name
    receipt = {
        "id": ident, "status": "failed", "reason": "fatal_error",
        "rollback": "not_needed", "healthy": False,
    }
    try:
        entries, _commit = validate(stage)
        manifest_file = stage / "manifest.json"
        manifest = json.loads(manifest_file.read_text()) if manifest_file.is_file() else {}
        schema_profile = manifest.get("profile") == SCHEMA_PROFILE
        inventory = (manifest.get("runtime_sha256", {})
                     if manifest_file.is_file() else {})
    except (OSError, ValueError, json.JSONDecodeError, SyntaxError):
        receipt["reason"] = "invalid_manifest"
        return receipt
    current = [None if not (DEST / e["path"]).exists() else digest(DEST / e["path"]) for e in entries]
    previous = [e["previous_sha256"] for e in entries]
    target = [e["target_sha256"] for e in entries]
    if all(
        (DEST / e["path"]).is_file() and not (DEST / e["path"]).is_symlink()
        and digest(DEST / e["path"]) == e["target_sha256"]
        for e in entries
    ):
        receipt.update(status="already_current", reason="none",
                       healthy=runtime_matches(inventory, {}) and health())
        if not receipt["healthy"]:
            receipt.update(status="failed", reason="preflight_unhealthy")
        return receipt
    if current != previous or not runtime_matches(inventory, dict(zip((e["path"] for e in entries), previous))):
        receipt["reason"] = "baseline_unknown"
        return receipt
    if not health():
        receipt["reason"] = "preflight_unhealthy"
        return receipt

    backup = BACKUPS / ident
    if backup.exists():
        receipt["reason"] = "backup_exists"
        return receipt
    backup.mkdir(parents=True, mode=0o700)
    stopped = False
    migration_started = False
    gateway_start_attempted = False
    changed = []
    if schema_profile:
        if not stop_gateway():
            receipt["reason"] = "stop_failed"
            return receipt
        stopped = True
    try:
        if schema_profile:
            try:
                backup_database(backup / "database.sqlite3")
            except ValueError as error:
                raise RuntimeError(str(error)) from error
            except Exception as error:
                raise RuntimeError("backup_failed") from error
        for e in entries:
            source = DEST / e["path"]
            target_backup = backup / e["path"]
            if e.get("operation") != "create":
                target_backup.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                shutil.copy2(source, target_backup)
        for e in entries:
            install(stage / e["path"], DEST / e["path"], ident,
                    create=e.get("operation") == "create")
            changed.append(e)
        if schema_profile:
            # The migration file is one of the staged entries and must be
            # installed before the selective runner can find it.
            migration_started = True
            apply_control_migration(stage)
            gateway_start_attempted = True
            if not start_gateway():
                raise RuntimeError("restart_failed")
        elif not restart():
            raise RuntimeError("restart_failed")
        if not ready():
            raise RuntimeError("post_apply_unhealthy")
        if [digest(DEST / e["path"]) for e in entries] != target or not runtime_matches(inventory, {}):
            raise RuntimeError("source_mismatch")
        receipt.update(status="deployed", reason="none", healthy=True)
    except Exception as error:
        known_reasons = {
            "restart_failed", "post_apply_unhealthy", "source_mismatch",
            "migration_runner_missing", "migration_environment_missing",
            "migration_failed", "rollback_service_stop_failed", "backup_failed",
            "unsupported_database", "database_not_absolute", "database_missing",
            "database_integrity_failed", "backup_integrity_failed",
        }
        receipt["reason"] = str(error) if str(error) in known_reasons else "apply_failed"
        if schema_profile and gateway_start_attempted:
            # A start attempt may have admitted writes even if it failed.
            # Never restore a pre-start snapshot or remove its migration ledger.
            journal_local(backup)
            receipt.update(rollback="failed", healthy=health(),
                           reason="rollback_failed")
            return receipt
        if changed or stopped:
            journal_local(backup)
            try:
                if schema_profile and migration_started:
                    # The DB backup is the only safe rollback for SQLite DDL;
                    # restoring files alone would leave the runtime/schema split.
                    if not stop_gateway():
                        raise RuntimeError("rollback_service_stop_failed")
                    restore_database(backup / "database.sqlite3")
                # Never delete a new file if it drifted after installation.
                if any(
                    (DEST / e["path"]).exists() and (
                        (DEST / e["path"]).is_symlink() or
                        not (DEST / e["path"]).is_file() or
                        digest(DEST / e["path"]) != e["target_sha256"]
                    )
                    for e in changed if e.get("operation") == "create"
                ):
                    raise RuntimeError("rollback_drift")
                if any(
                    (DEST / e["path"]).is_symlink() or
                    not (DEST / e["path"]).is_file() or
                    digest(DEST / e["path"]) not in (
                        e["previous_sha256"], e["target_sha256"]
                    )
                    for e in changed if e.get("operation") != "create"
                ):
                    raise RuntimeError("rollback_drift")
                for e in reversed(changed):
                    dest = DEST / e["path"]
                    if e.get("operation") == "create":
                        if dest.exists():
                            dest.unlink()
                    else:
                        install(backup / e["path"], dest, ident + "-rollback")
                restored = [
                    None if e.get("operation") == "create" and not (DEST / e["path"]).exists()
                    else digest(DEST / e["path"]) for e in entries
                ] == previous
                if restored and ((start_gateway() if schema_profile and stopped else restart())) and ready():
                    receipt.update(rollback="success", healthy=True)
                else:
                    receipt.update(rollback="failed", healthy=False)
                    receipt["reason"] = "rollback_failed"
            except Exception:
                receipt.update(rollback="failed", healthy=False)
                receipt["reason"] = "rollback_failed"
        return receipt
    return receipt


def write_receipt(stage: Path, payload: dict) -> None:
    owner = stage.stat().st_uid
    group = stage.stat().st_gid
    target = stage / "result.json"
    if target.exists():
        raise RuntimeError("receipt_already_exists")
    temporary = stage / ".result.tmp"
    with temporary.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.chown(temporary, owner, group)
    os.chmod(temporary, 0o600)
    os.replace(temporary, target)


def main() -> int:
    if len(sys.argv) != 2 or os.geteuid() != 0:
        return 2
    stage = Path(sys.argv[1])
    if not IDENT.fullmatch(stage.name):
        return 2
    lock_path = Path("/run/lock/codexbridge-gateway-deploy.lock")
    try:
        with lock_path.open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                result = {
                    "id": stage.name, "status": "failed",
                    "reason": "deploy_locked", "rollback": "not_needed",
                    "healthy": False,
                }
            else:
                try:
                    result = apply(stage)
                except Exception:
                    result = {
                        "id": stage.name, "status": "failed",
                        "reason": "fatal_error", "rollback": "failed",
                        "healthy": False,
                    }
    except OSError:
        result = {
            "id": stage.name, "status": "failed", "reason": "fatal_error",
            "rollback": "not_needed", "healthy": False,
        }
    try:
        write_receipt(stage, result)
    except (OSError, RuntimeError):
        return 3
    return 0 if result["status"] in {"deployed", "already_current"} and result["healthy"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
