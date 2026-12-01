"""Regression tests for explicit create-only Gateway release entries."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from scripts import gateway_deploy_worker as worker


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def entry(path: str, before: bytes | None, after: bytes) -> dict:
    result = {"path": path, "previous_sha256": digest(before) if before is not None else None,
              "target_sha256": digest(after)}
    if before is None:
        result["operation"] = "create"
    return result


def test_new_file_install_is_exclusive_and_preserves_owner_mode(tmp_path: Path) -> None:
    source = tmp_path / "source.py"
    source.write_text("value = 1\n")
    dest = tmp_path / "new_module.py"
    worker.install(source, dest, "unit", create=True)
    assert dest.read_bytes() == source.read_bytes()
    assert dest.stat().st_mode & 0o777 == 0o644
    with pytest.raises(RuntimeError, match="new_target_exists"):
        worker.install(source, dest, "unit2", create=True)
    assert dest.read_text() == "value = 1\n"


@pytest.mark.parametrize("new_file_changed", [False, True])
def test_rollback_only_deletes_new_file_when_hash_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, new_file_changed: bool
) -> None:
    destination = tmp_path / "live"
    destination.mkdir()
    backups = tmp_path / "backups"
    backups.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    existing_path = "gateway/app/services/store.py"
    new_path = "gateway/app/services/task_error_codes.py"
    for root in (destination, stage):
        (root / "gateway/app/services").mkdir(parents=True)
    (destination / existing_path).write_bytes(b"old contents")
    (stage / existing_path).write_bytes(b"new contents")
    (stage / new_path).write_bytes(b"new module")
    entries = [entry(existing_path, b"old contents", b"new contents"),
               entry(new_path, None, b"new module")]
    monkeypatch.setattr(worker, "DEST", destination)
    monkeypatch.setattr(worker, "BACKUPS", backups)
    monkeypatch.setattr(worker, "validate", lambda _stage: (entries, "test"))
    monkeypatch.setattr(worker, "health", lambda: True)
    monkeypatch.setattr(worker, "restart", lambda: False)
    if new_file_changed:
        original_install = worker.install
        def raced_install(source, dest, marker, **kwargs):
            original_install(source, dest, marker, **kwargs)
            if kwargs.get("create"):
                dest.write_bytes(b"changed by another actor")
        monkeypatch.setattr(worker, "install", raced_install)
    outcome = worker.apply(stage)
    assert outcome["status"] == "failed"
    if new_file_changed:
        assert outcome["rollback"] == "failed"
        assert (destination / new_path).read_bytes() == b"changed by another actor"
    else:
        assert (destination / new_path).exists() is False
        assert (destination / existing_path).read_bytes() == b"old contents"


def test_new_file_creation_does_not_modify_existing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    destination = tmp_path / "live"
    destination.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    backups = tmp_path / "backups"
    backups.mkdir()
    path = "gateway/app/services/task_error_codes.py"
    for root in (destination, stage):
        (root / "gateway/app/services").mkdir(parents=True)
    (stage / path).write_text("ok = True\n")
    entries = [entry(path, None, b"ok = True\n")]
    monkeypatch.setattr(worker, "DEST", destination)
    monkeypatch.setattr(worker, "BACKUPS", backups)
    monkeypatch.setattr(worker, "validate", lambda _stage: (entries, "test"))
    monkeypatch.setattr(worker, "health", lambda: True)
    monkeypatch.setattr(worker, "restart", lambda: True)
    monkeypatch.setattr(worker, "ready", lambda: True)
    result = worker.apply(stage)
    assert result["status"] == "deployed"
    assert (destination / path).read_text() == "ok = True\n"
