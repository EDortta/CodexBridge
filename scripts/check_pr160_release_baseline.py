#!/usr/bin/env python3
"""Read-only release baseline gate for PR #160; never installs or restarts anything."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ACTIVE_AGENT = Path("/home/esteban/Sync/Projects/AI/CodexBridge-agent")
MERGED_SHA = "a4a0405b9645a939e97bcf5509ed4748e0290e2c"
GATEWAY_BASELINE = {
    "gateway/app/services/store.py": "291d353a0e26c23a5ca31b1f212e245f0c907253f5f728379e14ff33de9ca9f3",
    "gateway/app/services/agent_hub.py": "055d5cf6c0f110359ffc42b2c51e7b8638fcad40ae357f62c1fc700ca57afc8f",
    "gateway/app/mcp/server.py": "9504813f87d94dacff26f82dd01cafda554c916293ba831b336cdf21ee8d748a",
    "gateway/app/services/task_error_codes.py": None,
}
AGENT_BASELINE = {
    "agent/codex_bridge_agent/service.py": "9e514b57682f04adb0c5ac6f383294197124f432f232afc780fa90eda769e0e2",
    "agent/codex_bridge_agent/runners/codex.py": "13b4d97633e506ac070010024472ed41878ef41405a4361febc46e89d65a07b6",
}

def run(*args: str, cwd: Path | None = None, timeout: int = 30, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(args, cwd=cwd, input=input_bytes, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=False, timeout=timeout)

def digest(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()

def main() -> int:
    findings = []
    errors = []
    source = run("git", "cat-file", "-t", MERGED_SHA, cwd=ROOT)
    if source.returncode or source.stdout.strip() != b"commit":
        print("PREFLIGHT=failed\nREASON=missing_merge_commit")
        return 1
    def target(path: str) -> str:
        result = run("git", "show", MERGED_SHA + ":" + path, cwd=ROOT)
        if result.returncode:
            errors.append("source_missing:" + path)
            return "missing"
        return digest(result.stdout)

    remote_code = """
import hashlib, json, subprocess
from pathlib import Path
files = %r
out = {}
for p in files:
    f = Path("/opt/codex-bridge") / p
    out[p] = hashlib.sha256(f.read_bytes()).hexdigest() if f.is_file() and not f.is_symlink() else None
s = subprocess.run(["systemctl", "is-active", "codex-bridge-gateway"], capture_output=True, text=True)
print(json.dumps({"status": s.stdout.strip(), "files": out}, sort_keys=True))
""" % list(GATEWAY_BASELINE)
    connection = run("ssh", "-p", "2200", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                     "esteban@frida.inovacaosistemas.com.br", "python3 -", timeout=25,
                     input_bytes=remote_code.encode("utf-8"))
    if connection.returncode:
        errors.append("frida_ssh_or_read_failed")
        print("REMOTE_DIAGNOSTIC=ssh_exit_" + str(connection.returncode))
        remote = {}
    else:
        try:
            remote = json.loads(connection.stdout)
        except (ValueError, UnicodeDecodeError):
            errors.append("frida_response_invalid")
            remote = {}
    if remote.get("status") != "active":
        errors.append("gateway_not_active")
    for path, baseline in GATEWAY_BASELINE.items():
        actual = remote.get("files", {}).get(path)
        desired = target(path)
        ok = actual == baseline
        findings.append({"component": "gateway", "path": path, "baseline_match": ok,
                         "needs_change": actual != desired, "new_file": baseline is None})
        if not ok:
            errors.append("gateway_baseline_mismatch:" + path)
    agent_status = run("systemctl", "--user", "is-active", "codex-bridge-agent.service")
    if agent_status.returncode or agent_status.stdout.strip() != b"active":
        errors.append("agent_not_active")
    agent_branch = run("git", "branch", "--show-current", cwd=ACTIVE_AGENT)
    if agent_branch.returncode or agent_branch.stdout.strip() != b"feature/file-instruction-ws-bridge":
        errors.append("agent_branch_mismatch")
    agent_dirty = run("git", "status", "--porcelain", cwd=ACTIVE_AGENT)
    if agent_dirty.returncode or agent_dirty.stdout.strip():
        errors.append("agent_worktree_dirty")
    for path, baseline in AGENT_BASELINE.items():
        p = ACTIVE_AGENT / path
        actual = digest(p.read_bytes()) if p.is_file() and not p.is_symlink() else None
        desired = target(path)
        ok = actual == baseline
        findings.append({"component": "agent", "path": path, "baseline_match": ok,
                         "needs_change": actual != desired, "new_file": False})
        if not ok:
            errors.append("agent_baseline_mismatch:" + path)
    print("PREFLIGHT=" + ("success" if not errors else "failed"))
    print("SOURCE_COMMIT=" + MERGED_SHA)
    for finding in findings:
        print("FILE=" + json.dumps(finding, sort_keys=True))
    for error in errors:
        print("ERROR=" + error)
    print("DEPLOYMENT_EXECUTED=no")
    return 0 if not errors else 1

if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, subprocess.TimeoutExpired) as exc:
        print("PREFLIGHT=failed")
        print("ERROR=preflight_io_or_timeout")
        sys.exit(1)
