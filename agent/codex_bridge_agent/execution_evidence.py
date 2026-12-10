"""Publish only Agent-observed lifecycle facts via the operator's publisher."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from agent.codex_bridge_agent.config import AgentSettings


def publish_execution_evidence(settings: AgentSettings, project_id: str, task_id: str,
                               mission_id: str | None, lifecycle: dict, state: str) -> tuple[str, str | None]:
    if project_id not in settings.execution_evidence_projects:
        return "disabled", None
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", project_id):
        return "unavailable", None
    # Never include the prompt, engine output, diff, filesystem paths or env.
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", task_id):
        return "unavailable", None
    if mission_id is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", mission_id):
        return "unavailable", None
    now = datetime.now(timezone.utc)
    run_id = now.strftime("%Y%m%dT%H%M%SZ-") + uuid4().hex[:8]
    project = "CodexBridge" if project_id.casefold() == "codexbridge" else project_id
    directory = Path(settings.evidence_state_root) / project_id / "execution-lifecycle" / run_id
    relative = f"{project}/execution-lifecycle/{now:%Y-%m-%d}/{run_id}/manifest.json"
    report = {
        "schema": 1, "project": project, "feature": "execution-lifecycle",
        "timestamp_utc": now.isoformat(), "task_id": task_id, "mission_id": mission_id,
        "status": state, "branch": lifecycle.get("branch"), "commit": lifecycle.get("base_commit"),
        "lifecycle": lifecycle, "secrets_included": False,
    }
    publication = "unavailable"
    try:
        directory.mkdir(parents=True, mode=0o700, exist_ok=False)
        (directory / "manifest.json").write_text(json.dumps(report, indent=2) + "\n")
        envelope = directory / "publisher-envelope.json"
        envelope.write_text(json.dumps({"relative_path": relative, "report": report}) + "\n")
        publisher = settings.execution_evidence_publisher
        if publisher and Path(publisher).is_file():
            queued = subprocess.run([sys.executable, publisher, "enqueue", "--file", str(envelope)],
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
            publication = "queued" if queued.returncode == 0 else "enqueue_failed"
            if publication == "queued":
                flushed = subprocess.run([sys.executable, publisher, "flush"],
                                         stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
                if flushed.returncode == 0 and f"published={relative}".encode() in flushed.stdout.splitlines():
                    publication = "published"
        (directory / "publication.json").write_text(json.dumps({
            "status": publication, "relative_path": relative,
        }) + "\n")
    except (OSError, subprocess.TimeoutExpired):
        publication = "publisher_error"
    return publication, run_id
