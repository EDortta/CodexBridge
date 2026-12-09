"""Verify an operator-approved GitHub source ref for Worker task creation."""

from __future__ import annotations

import asyncio
import re

from gateway.app.services.worker_dispatch_candidate import WorkerDispatchCandidate


class WorkerSourceDenied(ValueError):
    """The requested source cannot be verified."""


async def require_github_source_tip(
    candidate: WorkerDispatchCandidate, *, approved_repository: str
) -> None:
    """Require the exact source SHA at the approved repository's branch tip.

    The caller supplies the repository from operator-approved configuration.
    The branch and SHA come from the validated candidate. An older commit
    requires a separate ancestry verifier and is rejected by this check.
    """
    if not re.fullmatch(
        r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*",
        approved_repository,
    ):
        raise WorkerSourceDenied("invalid approved GitHub repository")

    ref = f"refs/heads/{candidate.source_branch}"
    remote = f"https://github.com/{approved_repository}.git"
    try:
        process = await asyncio.create_subprocess_exec(
            "git", "-c", "credential.helper=", "-c", "http.followRedirects=false",
            "ls-remote", "--exit-code", "--refs", "--", remote, ref,
            cwd="/",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"},
        )
    except OSError as exc:
        raise WorkerSourceDenied("Git source verification unavailable") from exc

    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=10)
    except (TimeoutError, asyncio.CancelledError) as exc:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise WorkerSourceDenied("Git source verification timed out") from exc

    expected = f"{candidate.source_commit}\t{ref}".encode("ascii")
    if process.returncode != 0 or stdout.splitlines() != [expected]:
        raise WorkerSourceDenied("source SHA does not match the approved branch tip")
