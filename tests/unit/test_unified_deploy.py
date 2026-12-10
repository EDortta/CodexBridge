"""Pinned release selection and isolated deployment safety, no live services."""
from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from scripts import codexbridge_deploy as cli
from scripts import agent_release_worker as agent_worker


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def source(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-b", "development")
    git(source, "config", "user.email", "test@example.invalid")
    git(source, "config", "user.name", "Test")
    for name in ("agent/app.py", "gateway/app.py", "shared/protocol.py"):
        p = source / name
        p.parent.mkdir(exist_ok=True)
        p.write_text("value = 1\n")
    git(source, "add", ".")
    git(source, "commit", "-m", "base")
    base = git(source, "rev-parse", "HEAD")
    active = tmp_path / "active"
    git(source, "worktree", "add", "-b", cli.agent.BRANCH, str(active), base)
    (source / "agent/app.py").write_text("value = 2\n")
    (source / "agent/new.py").write_text("new = True\n")
    (source / "gateway/app.py").write_text("value = 3\n")
    git(source, "add", ".")
    git(source, "commit", "-m", "release")
    target = git(source, "rev-parse", "HEAD")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "--bare", str(source), str(origin)], check=True)
    git(source, "remote", "add", "origin", str(origin))
    monkeypatch.setattr(cli, "ROOT", source)
    monkeypatch.setattr(cli.agent, "active_preflight", lambda: active)
    return source, active, base, target


def test_remote_branch_pinned_without_checkout_change(source):
    repo, active, base, target = source
    git(repo, "checkout", "--detach", base)
    assert cli.resolve_ref("development") == target
    assert git(repo, "rev-parse", "HEAD") == base
    assert git(active, "rev-parse", "HEAD") == base
    assert git(repo, "for-each-ref", "refs/codexbridge/deploy/") == ""
    assert cli.resolve_ref(target) == target


def test_agent_plan_preserves_branch_and_supports_new_file(source):
    _, active, base, target = source
    plan = cli.agent_plan(base, target, *cli.validate_range(base, target, "agent"))
    assert plan["files"] == ["agent/app.py", "agent/new.py"]
    assert plan["baseline_sha256"]["agent/new.py"] is None
    assert git(active, "branch", "--show-current") == cli.agent.BRANCH
    assert not (active / "agent/new.py").exists()


def test_local_only_runtime_change_blocks(source):
    _, active, base, target = source
    (active / "agent/app.py").write_text("local_only = True\n")
    git(active, "commit", "-am", "preserve me")
    with pytest.raises(ValueError, match="local_runtime_commit_requires_review"):
        cli.agent_plan(base, target, *cli.validate_range(base, target, "agent"))


def test_gateway_plan_checks_unchanged_and_changed_bytes(source, monkeypatch):
    _, _, base, target = source
    old, new = cli.validate_range(base, target, "gateway")
    live = cli.hashes(base, old)
    monkeypatch.setattr(cli.gateway, "ssh", lambda *a, **kw: SimpleNamespace(
        returncode=0, stdout=json.dumps(live)))
    plan = cli.gateway_plan(base, target, old, new)
    assert [e["path"] for e in plan["files"]] == ["gateway/app.py"]
    live["shared/protocol.py"] = "a" * 64
    with pytest.raises(ValueError, match="gateway_runtime_drift"):
        cli.gateway_plan(base, target, old, new)


def test_schema_change_denied(source):
    repo, _, base, target = source
    (repo / "migrations").mkdir()
    (repo / "migrations/0001.sql").write_text("select 1;")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "schema")
    with pytest.raises(ValueError, match="separate_schema"):
        cli.validate_range(base, git(repo, "rev-parse", "HEAD"), "agent")


def test_cli_check_never_apply_and_apply_uses_exact_pin(source, monkeypatch, tmp_path):
    _, _, base, target = source
    monkeypatch.setattr(cli.agent, "JOBS", tmp_path / "jobs")
    calls = []
    monkeypatch.setattr(cli.agent, "main", lambda argv, **kw: calls.append((argv, kw)) or 0)
    args = ["--target", "agent", "--node", "devel3", "--ref", "development", "--from-ref", base]
    assert cli.main(args) == 0
    assert calls == []
    assert cli.main(args + ["--apply"]) == 0
    assert calls[0][0] == ["--apply"]
    assert calls[0][1]["release"]["source_commit"] == target


@pytest.mark.parametrize("ready", [True, False])
def test_agent_actual_git_new_module_and_rollback(source, tmp_path, monkeypatch, ready):
    _, active, base, target = source
    manifest = cli.agent_plan(base, target, *cli.validate_range(base, target, "agent"))
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "manifest.json").write_text(json.dumps({"schema": 1, **manifest}))
    for name in manifest["files"]:
        path = stage / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(cli.bytes_at(target, name))
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"project": "codexbridge", "branch": cli.agent.BRANCH, "root": str(active)}))
    monkeypatch.setattr(agent_worker, "ACTIVE_ROOT", active)
    monkeypatch.setattr(agent_worker, "OPERATOR_CONFIG", config)
    monkeypatch.setattr(agent_worker, "service_pid", lambda: 1234)
    original_readlink = agent_worker.os.readlink
    monkeypatch.setattr(agent_worker.os, "readlink",
                        lambda p, *a, **kw: str(active) if str(p) == "/proc/1234/cwd" else original_readlink(p, *a, **kw))
    monkeypatch.setattr(agent_worker, "restart", lambda: True)
    outcomes = iter([ready, True])
    monkeypatch.setattr(agent_worker, "ready", lambda *_a: next(outcomes))
    result = agent_worker.apply(stage)
    assert result["status"] == ("deployed" if ready else "failed"), result
    assert result["rollback"] == ("not_needed" if ready else "success")
    assert (active / "agent/new.py").exists() is ready
    assert git(active, "branch", "--show-current") == cli.agent.BRANCH
    assert git(active, "status", "--porcelain") == ""


def test_pending_receipt_blocks_second_apply(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.agent, "JOBS", tmp_path)
    (tmp_path / "ag-pending.json").write_text(json.dumps({"state": "pending", "evidence": "pending"}))
    with pytest.raises(ValueError, match="unreconciled_deployment"):
        cli.ensure_no_pending(cli.agent)
