#!/usr/bin/env python3
"""Ref-selected code-only release frontend; existing detached workers do the apply."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
from uuid import uuid4

# Executed from scripts/; reuse the established controllers and receipts.
if __package__:
    from . import deploy_agent as agent, deploy_gateway as gateway
else:
    import deploy_agent as agent
    import deploy_gateway as gateway

ROOT = Path(__file__).resolve().parents[1]
PROFILE = "ref-code-only"
SHA = re.compile(r"[0-9a-f]{40}")
BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9/_.-]{0,120}")
PY_PATH = re.compile(r"(?:agent|gateway|shared)/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+\.py")


def git(*args: str, root: Path | None = None) -> str:
    return subprocess.check_output(["git", "-C", str(root or ROOT), *args],
                                   stderr=subprocess.DEVNULL, text=True, timeout=90).strip()


def resolve_ref(ref: str) -> str:
    """Only an explicit local commit SHA or the current tip of an origin branch."""
    if SHA.fullmatch(ref):
        return git("rev-parse", "--verify", ref + "^{commit}")
    if not BRANCH.fullmatch(ref):
        raise ValueError("invalid_release_ref")
    git("check-ref-format", "refs/heads/" + ref)
    temporary = "refs/codexbridge/deploy/" + uuid4().hex
    try:
        git("fetch", "--no-tags", "--no-write-fetch-head", "--refmap=",
            "origin", "refs/heads/" + ref + ":" + temporary)
        return git("rev-parse", "--verify", temporary + "^{commit}")
    finally:
        git("update-ref", "-d", temporary)


def runtime_tree(commit: str, target: str, *, root: Path | None = None) -> dict[str, str]:
    scopes = (target, "shared")
    rows = git("ls-tree", "-r", commit, "--", *scopes, root=root)
    result = {}
    for row in rows.splitlines():
        metadata, path = row.split("\t", 1)
        mode, kind, blob = metadata.split()
        if not path.endswith(".py"):
            continue
        if not PY_PATH.fullmatch(path) or mode != "100644" or kind != "blob":
            raise ValueError("unsupported_runtime_path")
        result[path] = blob
    return result


def bytes_at(commit: str, path: str, *, root: Path | None = None) -> bytes:
    return subprocess.check_output(["git", "-C", str(root or ROOT), "show", f"{commit}:{path}"], timeout=30)


def hashes(commit: str, tree: dict[str, str]) -> dict[str, str]:
    return {path: agent.sha(bytes_at(commit, path)) for path in tree}


def validate_range(base: str, desired: str, target: str) -> tuple[dict, dict]:
    git("merge-base", "--is-ancestor", base, desired)
    # Dependencies, schema and service configuration need independent release
    # gates. Do not silently deploy only half of a non-code release.
    blocked = git("diff", "--name-only", base, desired, "--",
                  "migrations", "pyproject.toml", "deploy", ".env.example",
                  "requirements*.txt", "uv.lock", "poetry.lock", "gateway/Dockerfile")
    if blocked:
        raise ValueError("release_requires_separate_schema_dependency_or_config_gate")
    non_python = git("diff", "--name-only", base, desired, "--", target, "shared")
    if any(not PY_PATH.fullmatch(name) for name in non_python.splitlines()):
        raise ValueError("non_python_runtime_change_requires_separate_release")
    before = runtime_tree(base, target)
    after = runtime_tree(desired, target)
    if before.keys() - after.keys():
        raise ValueError("runtime_deletion_requires_separate_release")
    if not after:
        raise ValueError("empty_runtime_tree")
    return before, after


def last_base(controller) -> str:
    """Only a completed, remotely published unified release is a baseline."""
    candidates = []
    for path in controller.JOBS.glob("*.json"):
        job = json.loads(path.read_text())
        if (job.get("release_profile") == PROFILE and job.get("state") == "success"
                and job.get("evidence") == "published"):
            candidates.append((job["id"], job.get("source_commit") or job.get("commit")))
    if not candidates:
        raise ValueError("first_release_requires_from_ref")
    result = max(candidates)[1]
    if not isinstance(result, str) or not SHA.fullmatch(result):
        raise ValueError("invalid_release_receipt")
    return result


def ensure_no_pending(controller) -> None:
    for path in controller.JOBS.glob("*.json"):
        job = json.loads(path.read_text())
        if job.get("state") not in {"success", "failed"} or job.get("evidence") != "published":
            raise ValueError("unreconciled_deployment:" + path.stem)


def local_hash(root: Path, name: str) -> str | None:
    dest = root / name
    if dest.is_symlink() or dest.parent.resolve() != dest.parent or not dest.parent.is_dir():
        raise ValueError("unsafe_or_missing_runtime_parent:" + name)
    if not dest.exists():
        return None
    if not dest.is_file():
        raise ValueError("invalid_runtime_file:" + name)
    return agent.sha(dest.read_bytes())


def agent_plan(base: str, desired: str, before: dict, after: dict) -> dict:
    root = agent.active_preflight()
    head = git("rev-parse", "HEAD", root=root)
    ancestor = git("merge-base", head, desired, root=root)
    original = runtime_tree(head, "agent", root=root)
    common = runtime_tree(ancestor, "agent", root=root)
    if original.keys() - after.keys():
        raise ValueError("local_runtime_deletion_requires_review")
    baseline, target = {}, {}
    for name, blob in sorted(after.items()):
        raw = bytes_at(desired, name)
        compile(raw, name, "exec")
        actual = local_hash(root, name)
        wanted = agent.sha(raw)
        if actual == wanted:
            if original.get(name) != blob:
                raise ValueError("untracked_or_dirty_runtime_file:" + name)
            continue
        # Existing mixed, manually deployed releases can be reconciled only
        # if each changed module matches the approved base or Git ancestor.
        local_blob = original.get(name)
        if local_blob not in {common.get(name), before.get(name), blob}:
            raise ValueError("local_runtime_commit_requires_review:" + name)
        if local_blob is None and actual is not None:
            raise ValueError("untracked_runtime_file:" + name)
        if local_blob is not None and actual != agent.sha(bytes_at(head, name, root=root)):
            raise ValueError("installed_runtime_drift:" + name)
        baseline[name], target[name] = actual, wanted
    return {"profile": PROFILE, "active_root": str(root), "active_branch": agent.BRANCH,
            "baseline_commit": head, "source_commit": desired,
            "baseline_sha256": baseline, "desired_sha256": target, "files": list(target)}


REMOTE_READ = """import hashlib,json, pathlib, subprocess, sys, urllib.request
root=pathlib.Path('/opt/codex-bridge')
names=json.loads(sys.argv[1])
result={}
for name in names:
    p=root/name
    if p.is_symlink() or not p.parent.is_dir() or p.parent.resolve()!=p.parent or (p.exists() and not p.is_file()):
        raise SystemExit(2)
    result[name]=hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
if subprocess.run(['systemctl','is-active','--quiet','codex-bridge-gateway']).returncode:
    raise SystemExit(2)
with urllib.request.urlopen("http://127.0.0.1:18080/health", timeout=5) as response:
    if response.status != 200 or json.load(response).get("status") != "ok":
        raise SystemExit(2)
print(json.dumps(result))
"""


def gateway_plan(base: str, desired: str, before: dict, after: dict) -> dict:
    old, new = hashes(base, before), hashes(desired, after)
    command = "python3 -c " + shlex.quote(REMOTE_READ) + " " + shlex.quote(json.dumps(sorted(new)))
    observed = gateway.ssh(command, timeout=30)
    if observed.returncode:
        raise ValueError("gateway_preflight_unavailable")
    live = json.loads(observed.stdout)
    if not isinstance(live, dict) or set(live) != set(new):
        raise ValueError("gateway_preflight_invalid")
    entries = []
    for name, wanted in sorted(new.items()):
        current = live[name]
        previous = old.get(name)
        if current == wanted:
            continue
        if current != previous:
            raise ValueError("gateway_runtime_drift:" + name)
        compile(bytes_at(desired, name), name, "exec")
        entry = {"path": name, "previous_sha256": previous, "target_sha256": wanted}
        if previous is None:
            entry["operation"] = "create"
        entries.append(entry)
    return {"schema": 1, "target": "frida", "profile": PROFILE, "files": entries,
            "runtime_sha256": new}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True, choices=("gateway", "agent"))
    parser.add_argument("--node", choices=("devel3",), help="Agent target (run on devel3)")
    parser.add_argument("--ref", default="development", help="origin branch or pinned commit")
    parser.add_argument("--from-ref", help="verified installed source commit; needed on first use")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true")
    group.add_argument("--apply", action="store_true")
    group.add_argument("--resume", metavar="DEPLOY_ID")
    group.add_argument("--status", metavar="DEPLOY_ID")
    args = parser.parse_args(argv)
    if args.target == "agent" and args.node != "devel3":
        parser.error("--node devel3 is required for agent")
    if args.target == "gateway" and args.node:
        parser.error("--node is only for agent")
    controller = agent if args.target == "agent" else gateway
    if args.resume or args.status:
        return controller.main(["--resume", args.resume] if args.resume else ["--status", args.status])
    try:
        if args.apply:
            ensure_no_pending(controller)
        desired = resolve_ref(args.ref)
        base = resolve_ref(args.from_ref) if args.from_ref else last_base(controller)
        before, after = validate_range(base, desired, args.target)
        manifest = (agent_plan(base, desired, before, after) if args.target == "agent"
                    else gateway_plan(base, desired, before, after))
        print("BASE_REF=" + base, flush=True)
        print("RELEASE_REF=" + desired, flush=True)
        if not manifest["files"]:
            print("DEPLOY_STATE=already_current")
            print("No changes; no restart. No new deployment receipt.")
            return 0
        print("FILES=" + str(len(manifest["files"])), flush=True)
        if not args.apply:
            print("PREFLIGHT=OK\nMODE=CHECK_ONLY")
            return 0
        release = manifest if args.target == "agent" else (manifest, args.ref, desired)
        return controller.main(["--apply"], release=release)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        reason = exc.args[0] if type(exc) in (ValueError, RuntimeError) else type(exc).__name__
        print("PREFLIGHT=BLOCKED\nREASON=" + str(reason), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
