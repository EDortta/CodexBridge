# Worker admission → Gateway dispatch: eligibility contract

**Historical status (first slice):** candidate normalization only. The
Git-SSH → Worker → Gateway admission path was verified live on 2026-11-06
(with three PASS evidence manifests in `development-evidences`); the
smoke request was removed from `codexbridge-control`. No new request is
dispatched by this change.

## One execution plane

The Worker observes immutable requests by Git SSH and forwards them to
`/control/worker-intake/requests`. It does **not** execute them. The
Gateway must dispatch via the existing Mission/TaskModel → Executor →
Agent protocol. It must never invent a second shell executor in the Worker.

## Candidate, not permission

`gateway/app/services/worker_dispatch_candidate.py` converts a validated
transport request to a **non-authorizing, immutable** candidate:

- `analyze` → existing `TaskMode.ANALYZE`; `test` → `TaskMode.TEST`.
- `verify` and `build` are **not enabled**. They have no approved
  one-to-one mapping to current TaskMode/capability semantics.
- Only **one explicitly selected Node** is accepted for this first cut.
  `targets.mode=all` or multiple Nodes require a separate scheduling model.
- `parameters` stays empty; no shell command, arbitrary instruction,
  file patch or delivery request can arrive from the control branch.
- Always require an active workspace binding; allow no push/delivery.

## Mandatory gates BEFORE TaskModel creation

1. Re-read the admitted `(project_id, request_id)` ledger entry and verify
   canonical payload digest, exact worker identity and `admitted` state.
2. Verify the operator-issued Worker project lease is still active.
3. Resolve the **operator-approved** project/repository association and
   independently verify the immutable source commit belongs to the approved
   repository/branch. Never infer forge authority from the JSON envelope.
4. Resolve the selected Node to an enabled Node and authenticated Executor.
   Never use a user-supplied executor ID.
5. Require an **active** WorkspaceBinding and ProjectAuthorization for that
   Node, then reuse `store.require_active_node_project_authorization` and
   `store.create_task(require_active_binding=True)`.
6. Obtain a **separate, attributable operator execution approval**. Worker
   project activation only permits *intake*, not execution. Preserve human
   decision/audit events.
7. Persist a unique request→Mission/Task correlation **atomically before
   dispatch**; replay must return the prior identity and never create a new
   task. Crash and concurrent pollers may not produce duplicate execution.
8. Require the Executor to independently enforce its allowed project/mode
   and verify the pinned commit before doing work. If any check fails, deny.
9. Publish sanitized state/receipt/evidence; never raw credentials, local
   workspace paths, or source contents in the evidence manifest.

**Next slice:** model operator execution approval and durable correlation,
then wire the Gateway into the existing mission scheduler. No deployment,
SSH access, daemon restart, or new control-branch request is part of this PR.

## Execution grant implementation (2026-11-10)

The independent eight-hour authorization is exposed by admin-only
`POST /control/worker-execution-grants` and
`POST /control/worker-execution-grants/{grant_id}/revoke`.
The required JSON request is
`{"workerId":"w1","projectId":"codexbridge","nodeId":"devel3","repository":"EDortta/CodexBridge","modes":["analyze","test"]}`.
Before granting, the Gateway verifies operator admin identity, bound repository,
enabled project/Node/Executor, active workspace binding, capabilities and
project allowed modes. The transactional grant service also requires an
active operator-issued intake lease, serializes grants, refuses conflicting
active scopes and never extends a reissued grant. Revocation blocks future
starts; it does not claim to stop already-running work. Apply migration 0023
as part of the normal release process before enabling this route.

**This does not authorize a task by itself:** dispatch still requires admitted
request digest, exact source commit and approved repository, node eligibility,
new grant, and durable idempotent Mission correlation. Until those checks and
the dispatch bridge are implemented there is no automatic Worker execution.


## Durable correlation reservation (migration 0024)

`worker_mission_correlations` has a unique `(project_id, request_id)`
primary key and optional, uniquely indexed `mission_id`/`task_id`. The
reservation service serializes competing writers using the established
`worker_lease_serialization` guard; checks the admitted ledger's exact
worker, payload digest, source SHA and operation; and requires a separate,
active execution grant for the selected Node, repository and mode.

Exact replays return the existing reservation even after grant expiry; a
replay never renews permission. Changed scope is a conflict. A reserved row
contains no Mission or Task and causes **no execution**.

**Previously blocked:** independent forge/branch-to-commit verification, active
intake lease at execution time, Node/Executor/WorkspaceBinding/ProjectAuthorization
revalidation, atomic Mission/Task creation and correlation finalization,
recovery of abandoned reservations, and Executor-side pinned-commit checks.
Do not expose this reservation as a dispatch endpoint or interpret the
`reserved` state as execution approval. Apply migration 0024 only with
the normal Gateway deployment process, after 0023.


## PR 167: enabled analyze dispatch

Only `codexbridge-control`, `analyze`, one explicitly selected Node and empty
parameters can start a task. Other valid transport requests remain admission-only.
The existing 202 intake response retains `state=admitted` and `created`
(admission creation); `dispatchState=created` with `taskId` means a durable
Mission/Task exists, not that the Agent has finished. `not_authorized` means
no task was created. The Worker records only this sanitized receipt.

The Gateway serializes admission and task creation with the lease guard,
checks the original ledger identity/digest, project binding, active lease,
enabled Node and uniquely enabled connected Executor, active WorkspaceBinding,
read permission, execution grant and exact approved public GitHub branch tip.
It flushes Mission, Task and correlation in the same transaction, commits, then
nudges AgentHub. An exact replay returns the original task ID, including after
lease/grant revocation, without nudging the queue. Worker credential revocation
still blocks authentication. The selected Node/lease/grant are checked again
when the queued task is claimed. A revoked queued task is failed, not started.

The Agent must advertise `worker_source_pin` on its current authenticated
connection. An old Agent is not eligible. It checks its own project registry,
mode and read capability, confirms the configured origin is the approved GitHub
repository, fetches only the approved object (depth one) from its local authorized
repository into a temporary isolated checkout, verifies HEAD and clean status before
starting Codex in read-only sandbox. Missing local SHA fails closed: fetch the
approved source into the authorized repository first. The operator's current
branch and dirty files are not changed. No delivery or continuation is allowed.
The result carries a verified pin; MCP `get_task_result` returns
`worker_source={request_id,commit,repository,verified}` and rejects a successful
result without matching source proof. The existing MCP executor_status exposes
the live pin support flag. The source may move upstream after task creation;
the approved immutable SHA remains the only revision eligible for that task.

A crash after RUNNING commit but before WebSocket delivery can leave the
attempt lost; automatic re-execution is deliberately not implemented. Use
a new request ID under fresh authorization, never mutate an old request.
This is exactly-once Task creation, not a claim of exactly-once distributed
process execution in the presence of arbitrary crashes.

### Operational prerequisite

Gateway migrations 0020–0024 and updated Gateway/shared code, updated
Agent/shared code, and an active read-only Worker grant are required.
The old code-only deploy manifests do not cover this release; do not use
them as if they did. Deploy must be separately authorized and staged with
the operator's verified live baseline; no allowlist/config change is implied.
The existing control request `mvp-analyze-20261209-01` stays immutable.
After deployment, use a new request ID and current `development` branch tip.
