"""The schema preflight is privileged read-only and fail-closed."""
from __future__ import annotations

import subprocess

import pytest

from scripts import codexbridge_deploy as deploy


def result(code: int, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(["ssh"], code, stdout, stderr)


def test_schema_read_uses_noninteractive_sudo_without_secrets(monkeypatch):
    calls = []
    monkeypatch.setattr(deploy.gateway, "ssh", lambda command, **kwargs: (
        calls.append((command, kwargs)) or result(0, '{"files": {}, "ledger_pending": []}')
    ))

    observed = deploy.privileged_schema_read("/usr/bin/python3 -c 'probe'")

    assert observed.returncode == 0
    assert len(calls) == 1
    assert calls[0][0].startswith("sudo -n -- /usr/bin/python3")
    assert calls[0][1].get("stdin") is None


def test_schema_read_requests_password_only_after_sudo_auth_failure(monkeypatch):
    calls = []
    responses = iter([
        result(1, stderr="sudo: a password is required\n"),
        result(0, '{"files": {}, "ledger_pending": []}'),
    ])
    monkeypatch.setattr(deploy.gateway, "ssh", lambda command, **kwargs: (
        calls.append((command, kwargs)) or next(responses)
    ))
    monkeypatch.setattr(deploy.getpass, "getpass", lambda _prompt: "not-a-real-secret")

    deploy.privileged_schema_read("/usr/bin/python3 -c 'probe'")

    assert len(calls) == 2
    assert calls[1][0].startswith("sudo -S -p '' -- /usr/bin/python3")
    assert calls[1][1]["stdin"] == "not-a-real-secret\n"
    assert "not-a-real-secret" not in calls[0][0]
    assert "not-a-real-secret" not in calls[1][0]


def test_schema_read_rejected_password_fails_closed(monkeypatch):
    monkeypatch.setattr(deploy.gateway, "ssh", lambda *_a, **_kw: result(
        1, stderr="sudo: a password is required\n"
    ))
    monkeypatch.setattr(deploy.getpass, "getpass", lambda _prompt: "rejected")

    with pytest.raises(ValueError, match="gateway_schema_preflight_authorization"):
        deploy.privileged_schema_read("/usr/bin/python3 -c 'probe'")


def test_schema_read_does_not_prompt_for_non_auth_failure(monkeypatch):
    prompted = []
    monkeypatch.setattr(deploy.gateway, "ssh", lambda *_a, **_kw: result(
        1, stderr="probe: database read failed\n"
    ))
    monkeypatch.setattr(deploy.getpass, "getpass", lambda _prompt: prompted.append(True))

    with pytest.raises(ValueError, match="gateway_schema_preflight_read"):
        deploy.privileged_schema_read("/usr/bin/python3 -c 'probe'")
    assert not prompted


def test_schema_read_reports_ssh_category_without_raw_stderr(monkeypatch):
    monkeypatch.setattr(deploy.gateway, "ssh", lambda *_a, **_kw: result(
        255, stderr="ssh: connect to host frida port 2200: Connection timed out\n"
    ))

    with pytest.raises(ValueError, match="gateway_schema_preflight_ssh") as failure:
        deploy.privileged_schema_read("/usr/bin/python3 -c 'probe'")
    assert "timed out" not in str(failure.value)


def test_schema_probe_is_read_only_and_cannot_leak_config_or_db(monkeypatch):
    probe = deploy.REMOTE_SCHEMA_READ
    assert "mode=ro" in probe
    assert "pragma quick_check" in probe
    assert "systemctl','is-active','--quiet'" in probe
    assert not any(token in probe for token in (
        "systemctl', 'stop'", "systemctl', 'restart'", "backup(",
        "apply_migrations", "print(env", "print(db",
    ))
