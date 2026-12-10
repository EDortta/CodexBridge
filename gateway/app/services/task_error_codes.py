"""Stable, non-sensitive task failure categories exposed to MCP clients.

Agent result.error is an untrusted free-text value. Never expose it directly:
it can contain host paths, subprocess arguments, and credential material.
"""
from __future__ import annotations

import re

# Codes produced by pre-runner denial paths. Additional codes must be reviewed
# here before being made visible to ChatGPT.
_EXACT_CODES = frozenset({
    "unknown_project",
    "issue_source_unsupported",
    "issue_ref_invalid",
    "sensitive_policy_blocked",
    "engine_not_implemented",
    "execution_failed",
    "worker_source_verification_failed",
    "invalid_worker_source_scope",
    "workspace_provisioning_failed",
    "workspace_integrity_failed",
    "implementation_no_changes",
    "execution_delivery_failed",
    "execution_lifecycle_unverified",
    "worker_dispatch_authorization_denied",
})
_CAPABILITY_CODE = re.compile(r"capability_not_configured:(analyze|review|test|edit|implement)\Z")


def task_failure_code(raw_error: object) -> str:
    """Fail closed for arbitrary errors, including arbitrary CLI exception text."""
    if not isinstance(raw_error, str):
        return "execution_failed"
    if raw_error in _EXACT_CODES or _CAPABILITY_CODE.fullmatch(raw_error):
        return raw_error
    return "executor_error"
