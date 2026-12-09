from __future__ import annotations

import asyncio
from pathlib import Path


async def run_git(project_root: Path, *args: str, timeout_seconds: float | None = None) -> tuple[int, str, str]:
    """Runs one `git` subcommand in `project_root`, capturing stdout/stderr.

    Shared by `collect_git_snapshot` below (read-only) and
    `agent/codex_bridge_agent/git_delivery.py` (the commit/push step, slice of
    #51) -- one process-spawning helper, not two copies that could drift on
    how errors are captured or decoded. `timeout_seconds` matters for exactly
    one caller: a `push` to an unreachable remote must not hang the executor
    forever (`git_delivery.py`'s own `git_push_timeout_seconds`).
    """
    process = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(project_root),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return 124, "", "timed out waiting for git"
    return process.returncode, stdout.decode("utf-8", errors="replace"), stderr.decode("utf-8", errors="replace")


async def collect_git_snapshot(project_root: Path, diff_max_chars: int) -> dict:
    branch_code, branch_out, _ = await run_git(project_root, "branch", "--show-current")
    commit_code, commit_out, _ = await run_git(project_root, "rev-parse", "HEAD")
    files_code, files_out, _ = await run_git(project_root, "status", "--short")
    stat_code, stat_out, _ = await run_git(project_root, "diff", "--stat")
    diff_code, diff_out, _ = await run_git(project_root, "diff", "--no-ext-diff", "--binary")
    return {
        "branch": branch_out.strip() if branch_code == 0 else None,
        "commit": commit_out.strip() if commit_code == 0 else None,
        "modified_files": [line.strip() for line in files_out.splitlines()] if files_code == 0 else [],
        "diff_stat": stat_out.strip() if stat_code == 0 else "",
        "diff": diff_out[:diff_max_chars] if diff_code == 0 else "",
    }



async def prepare_pinned_analysis(root: Path, destination: Path, pin: dict) -> None:
    """Use an isolated checkout of the exact locally available Git object.

    No resets, fetches, writes to the operator checkout, or arbitrary paths
    from the envelope. The operator may fetch the approved SHA beforehand.
    """
    import re

    if (not isinstance(pin, dict) or set(pin) != {"request_id", "commit", "repository"}
            or not isinstance(pin["commit"], str) or not re.fullmatch(r"[0-9a-f]{40}", pin["commit"])
            or not isinstance(pin["repository"], str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", pin["repository"])
            or not isinstance(pin["request_id"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", pin["request_id"])):
        raise ValueError("invalid_worker_source_pin")

    async def git(cwd, *args):
        code, output, _ = await run_git(cwd, *args, timeout_seconds=30)
        if code != 0:
            raise ValueError("worker_source_checkout_failed")
        return output.strip()

    remote = await git(root, "remote", "get-url", "origin")
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?", remote, re.I)
    if not match or match.group(1).lower() != pin["repository"].lower():
        raise ValueError("worker_source_repository_mismatch")
    if Path(await git(root, "rev-parse", "--show-toplevel")).resolve() != root.resolve():
        raise ValueError("worker_source_not_repository_root")
    destination.mkdir()
    await git(destination, "init", "--quiet")
    # Fetch only the pinned object from the authorized LOCAL repository. No
    # operator branches, dirty files, remotes or unrelated history are copied.
    await git(destination, "-c", "protocol.file.allow=always", "fetch", "--depth=1", "--no-tags",
              "--", str(root), pin["commit"])
    if await git(destination, "rev-parse", "FETCH_HEAD") != pin["commit"]:
        raise ValueError("worker_source_revision_mismatch")
    await git(destination, "-c", "core.hooksPath=/dev/null", "checkout", "--detach", pin["commit"])
    if (await git(destination, "rev-parse", "HEAD") != pin["commit"]
            or await git(destination, "status", "--porcelain", "--untracked-files=all")):
        raise ValueError("worker_source_revision_mismatch")
