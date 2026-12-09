#!/usr/bin/env python3
"""Operator-only live acceptance: publish one Git request, observe twice, read MCP.

Run only after the separately approved Gateway/Agent release and migrations.
No deployment, service restart, allowlist edits or direct MCP task submission.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen
from urllib.parse import urlsplit
from uuid import uuid4

from worker_watch import credential_env, gateway_intake, git_ssh_control

REPO = "EDortta/CodexBridge"
PROJECT = "codexbridge"
NODE = "devel3"
CONTROL = "codexbridge-control"
REMOTE = "git@github.com:" + REPO + ".git"


def post(base, path, data, token=None):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    with urlopen(Request(base + path, data=json.dumps(data).encode(),
                         headers=headers, method="POST"), timeout=30) as response:
        value = json.load(response)
    if not isinstance(value, dict):
        raise ValueError("invalid_response")
    return value


def mcp(base, token, name, arguments):
    value = post(base, "/mcp", {"jsonrpc": "2.0", "id": str(uuid4()), "method": "tools/call",
                 "params": {"name": name, "arguments": arguments}}, token)
    return value["result"]["structuredContent"]


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True,
                                   stderr=subprocess.DEVNULL, timeout=90).strip()


def publish(report):
    publisher = Path.home() / ".local/state/development-evidences/repo/publisher.py"
    if not publisher.is_file():
        raise RuntimeError("publisher_unavailable")
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
        envelope = Path(tmp) / "manifest.json"
        envelope.write_text(json.dumps({
            "relative_path": f"CodexBridge/worker-analyze/development/{now:%Y-%m-%d}/{report['run_id']}/manifest.json",
            "report": report,
        }))
        for args in (["enqueue", "--file", str(envelope)], ["flush"]):
            subprocess.run([sys.executable, str(publisher), *args], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)


def run(args, report):
    # Only local Worker configuration; never print secret or source text.
    config = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "codexbridge-worker/worker.env"
    for line in config.read_text().splitlines():
        key, sep, val = line.partition("=")
        if sep and key in ("CODEXBRIDGE_GATEWAY_URL", "CODEXBRIDGE_WORKER_TOKEN_FILE"):
            os.environ[key] = val.strip().strip('"')
    base = os.environ["CODEXBRIDGE_GATEWAY_URL"].rstrip("/")
    url = urlsplit(base)
    if url.scheme != "https" or url.username or url.password or url.path or url.query or url.fragment:
        raise ValueError("invalid_gateway_origin")
    worker_token = credential_env("CODEXBRIDGE_WORKER_TOKEN")
    if not worker_token:
        raise ValueError("worker_token_missing")
    admin = os.environ.get("CODEXBRIDGE_ADMIN_TOKEN")
    if not admin:
        admin = post(base, "/api/v1/auth/sign-in",
                     {"username": "esteban", "password": getpass.getpass("Control password (local): ")})["accessToken"]
    read_token = os.environ.get("CODEXBRIDGE_MCP_TOKEN") or admin
    status = mcp(base, read_token, "executor_status", {"executor_id": NODE})
    if not status.get("connected") or status.get("worker_source_pin") is not True:
        raise RuntimeError("gateway_or_agent_release_not_ready")
    report["checks"]["live_pin_support"] = True

    # Explicit operator invocation issues only the two bounded grants.
    post(base, "/control/workers/devel3/activate", {
        "projectId": PROJECT, "repository": REPO, "controlBranch": CONTROL,
    }, admin)
    grant = post(base, "/control/worker-execution-grants", {
        "workerId": NODE, "projectId": PROJECT, "nodeId": NODE,
        "repository": REPO, "modes": ["analyze"],
    }, admin)
    report["checks"]["execution_grant"] = grant.get("grantId")
    root = args.source.resolve(strict=True)
    git(root, "fetch", "origin", "development")
    sha = git(root, "rev-parse", "FETCH_HEAD")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("invalid_source_sha")
    # Do not publish if the approved branch moved during preparation.
    tip = git(root, "ls-remote", "--refs", REMOTE, "refs/heads/development")
    if tip != sha + "\trefs/heads/development":
        raise ValueError("source_tip_mismatch")
    report["source_commit"] = sha
    request_id = args.request_id
    envelope = {"schemaVersion": 1, "requestId": request_id, "project": PROJECT,
                "operation": "analyze", "source": {"branch": "development", "commit": sha},
                "targets": {"mode": "selected", "nodes": [NODE]}, "parameters": {}}
    with tempfile.TemporaryDirectory(prefix="worker-accept-") as tmp:
        workspace = Path(tmp)
        clone = workspace / "control"
        git(workspace, "clone", "--single-branch", "--branch", CONTROL, "--", REMOTE, str(clone))
        target = clone / ".codexbridge/requests" / (request_id + ".json")
        target.parent.mkdir(parents=True, exist_ok=True)
        # Never overwrite a request. A retry uses --observe-only instead.
        if args.observe_only:
            if not target.is_file():
                raise ValueError("existing_request_missing")
            envelope = json.loads(target.read_text())
            sha = envelope["source"]["commit"]
            report["source_commit"] = sha
        else:
            with target.open("x") as file:
                json.dump(envelope, file, indent=2)
                file.write("\n")
            git(clone, "add", str(target.relative_to(clone)))
            git(clone, "commit", "-m", "request: " + request_id)
            git(clone, "push", "origin", "HEAD:refs/heads/" + CONTROL)
        report["control_commit"] = git(clone, "rev-parse", "HEAD")
        os.environ["CODEXBRIDGE_GIT_CACHE"] = str(workspace / "cache")
        receipts = []
        for _ in range(2):
            observation, blobs = git_ssh_control(REPO, CONTROL, PROJECT)
            found = [blobs[x["sha"]] for x in observation["requests"]
                     if x["name"] == request_id + ".json"]
            if found != [envelope]:
                raise ValueError("git_observation_mismatch")
            receipt = gateway_intake(base, worker_token, observation, found[0])
            receipts.append(receipt)
            report["receipts"] = receipts
        task_id = receipts[0].get("taskId")
        if not task_id or receipts[1].get("taskId") != task_id or receipts[1].get("created") is not False:
            raise RuntimeError("single_task_not_proven")
        report["task_id"] = task_id
        report["checks"]["two_observations_same_task"] = True
        deadline = time.monotonic() + args.timeout
        while time.monotonic() < deadline:
            state = mcp(base, read_token, "get_task_status", {"task_id": task_id})
            report["checks"]["task_state"] = state["state"]
            if state["state"] in {"completed", "failed", "cancelled", "expired", "lost"}:
                break
            time.sleep(5)
        result = mcp(base, read_token, "get_task_result", {"task_id": task_id})
        report["checks"]["mcp_result_state"] = result.get("state")
        expected = {"request_id": request_id, "commit": sha, "repository": REPO, "verified": True}
        report["checks"]["mcp_verified_source"] = result.get("worker_source") == expected
        if result.get("state") != "completed" or not report["checks"]["mcp_verified_source"]:
            raise RuntimeError("terminal_verified_completion_not_proven")
        report["status"] = "pass"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--authorize", action="store_true", required=True,
                        help="Explicitly authorize bounded analyze grant and Git publication")
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--observe-only", action="store_true",
                        help="Observe an already published immutable request instead of publishing")
    parser.add_argument("--timeout", type=int, default=900)
    args = parser.parse_args()
    if not re.fullmatch(r"mvp-analyze-[A-Za-z0-9._-]{1,100}", args.request_id):
        parser.error("invalid acceptance request ID")
    if args.request_id == "mvp-analyze-20261209-01":
        parser.error("historical request must remain untouched")
    now = datetime.now(timezone.utc)
    report = {"schema": 1, "project": "CodexBridge", "feature": "worker-analyze",
              "branch": "development", "run_id": now.strftime("%H%M%S") + "-" + uuid4().hex[:8],
              "timestamp_utc": now.isoformat(), "request_id": args.request_id, "node": NODE,
              "status": "failure", "checks": {}, "secrets_included": False}
    try:
        run(args, report)
    except Exception as exc:
        # Exception strings can contain private host paths or untrusted output.
        report["failure_type"] = type(exc).__name__
        if isinstance(exc, RuntimeError) and re.fullmatch(r"[a-z_]+", str(exc)):
            report["failure_stage"] = str(exc)
    print(json.dumps(report, indent=2))
    try:
        publish(report)
    except Exception:
        print("Evidence publication failed; inspect publisher locally.", file=sys.stderr)
        return 2
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
