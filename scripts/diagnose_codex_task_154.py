#!/usr/bin/env python3
"""Issue #154 read-only Codex task failure probe; prints only safe diagnostic categories.

Run via scripts/run_file_ws_evidence.py. No deploy, no writes, no raw journal lines,
no secrets, no workspace mutation. Diagnostics are observations, not proof of root cause.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

SERVICE = "codex-bridge-agent.service"
TASK = "1c876872-c301-42f1-a178-f696f4b95437"


def run(argv: list[str], *, env: dict[str, str] | None = None, timeout: int = 12):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                              env=env, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None


def mark(name: str, category: str):
    print(f"{name}={category}", flush=True)


def main() -> int:
    r = run(["systemctl", "--user", "show", SERVICE, "-p", "MainPID", "--value"])
    if r is None or r.returncode:
        mark("SERVICE_QUERY", "UNAVAILABLE")
        return 2
    pid_text = r.stdout.strip()
    if not pid_text.isdecimal() or int(pid_text) == 0:
        mark("AGENT", "INACTIVE")
        return 2
    pid = int(pid_text)
    mark("AGENT", "ACTIVE")
    # Read the running process's environment without printing its contents.
    # Only allow-listed nonsecret keys enter the child CLI environment.
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
        pairs = (segment.split(b"=", 1) for segment in raw.split(bytes([0])) if b"=" in segment)
        runtime = {k.decode(errors="replace"): v.decode(errors="replace") for k, v in pairs}
    except (OSError, ValueError):
        mark("PROCESS_ENV", "UNAVAILABLE")
        return 2

    executable = runtime.get("CODEX_BRIDGE_AGENT_CODEX_BIN", "codex")
    path = runtime.get("PATH", os.defpath)
    found = shutil.which(executable, path=path)
    if not found:
        mark("CODEX_BINARY", "NOT_FOUND_ON_AGENT_PATH")
    else:
        mark("CODEX_BINARY", "FOUND")
        child_env = {k: runtime[k] for k in
                     ("HOME", "PATH", "LANG", "LC_ALL", "CODEX_HOME", "OPENAI_API_KEY")
                     if k in runtime}
        child_env.setdefault("PATH", path)
        child_env.setdefault("HOME", str(Path.home()))
        version = run([found, "--version"], env=child_env)
        mark("CODEX_VERSION_CHECK", "OK" if version and version.returncode == 0 else "FAILED")
        auth = run([found, "login", "status"], env=child_env)
        mark("CODEX_AUTH_CHECK", "OK" if auth and auth.returncode == 0 else
             ("FAILED" if auth is not None else "UNAVAILABLE"))

    # The journal may have no task-specific line for a pre-runner refusal.
    # Never emit the journal text: it may contain operator paths or sensitive data.
    journal = run(["journalctl", "--user", "-u", SERVICE,
                   "--since", "2026-11-30 11:35:00",
                   "--until", "2026-11-30 11:39:00", "--no-pager", "-o", "cat"])
    if journal is None or journal.returncode:
        mark("AGENT_JOURNAL", "UNAVAILABLE")
    else:
        mark("AGENT_JOURNAL", "TASK_ID_PRESENT" if TASK in journal.stdout else "NO_TASK_ID")

    # A failure without a matching journal line does not prove the dispatch
    # never reached this Agent: early task.result paths may have no logger.
    mark("DIAGNOSTIC", "COMPLETE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
