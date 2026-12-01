"""The PR160 Agent release cannot silently expand the PR145 release scope."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from scripts import agent_release_worker as worker
from scripts import deploy_agent as controller


def test_agent_profiles_are_separate_and_bounded() -> None:
    assert set(controller.FILES_BY_PROFILE) == {"agent-pr145", "agent-pr160"}
    assert set(worker.FILES_BY_PROFILE) == set(controller.FILES_BY_PROFILE)
    assert worker.FILES_BY_PROFILE == controller.FILES_BY_PROFILE
    assert controller.FILES_BY_PROFILE["agent-pr160"] == (
        "agent/codex_bridge_agent/service.py",
        "agent/codex_bridge_agent/runners/codex.py",
    )
    assert controller.FILES_BY_PROFILE["agent-pr145"] == (
        "agent/codex_bridge_agent/file_executor.py",
        "agent/codex_bridge_agent/file_ws_adapter.py",
    )


def test_agent_staging_uses_only_manifest_profile_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage_root = tmp_path / "stages"
    root = tmp_path / "source"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts/agent_release_worker.py").write_text("# worker\n")
    monkeypatch.setattr(controller, "ROOT", root)
    monkeypatch.setattr(controller, "STAGES", stage_root)
    files = list(controller.FILES_BY_PROFILE["agent-pr160"])
    content = {name: f"# {name}\n".encode() for name in files}
    monkeypatch.setattr(controller, "source_bytes", lambda _commit, name: content[name])
    manifest = {
        "profile": "agent-pr160",
        "files": files,
        "source_commit": "pinned",
        "desired_sha256": {
            name: hashlib.sha256(content[name]).hexdigest()
            for name in files
        },
    }
    stage = controller.stage({"id": "ag-test"}, manifest)
    persisted = json.loads((stage / "manifest.json").read_text())
    assert persisted["profile"] == "agent-pr160"
    assert persisted["files"] == files
    assert {str(p.relative_to(stage)) for p in stage.rglob("*.py")} == set(files) | {"worker.py"}


def test_worker_rejects_profile_path_mismatch_before_any_live_action(
    tmp_path: Path
) -> None:
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "manifest.json").write_text(json.dumps({
        "schema": 1,
        "profile": "agent-pr160",
        "files": list(worker.FILES_BY_PROFILE["agent-pr145"]),
    }))
    result = worker.apply(stage)
    assert result["status"] == "failed"
    assert result["reason"] == "manifest_invalid"
