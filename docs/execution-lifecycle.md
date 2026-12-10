# Execution Lifecycle & Evidence

The first Ouroboros attempt failed before editing: the engine tried to create a
worktree inside its sandbox, used a different branch, then exited zero with no
changes. This lifecycle moves Git provisioning out of the provider and into the
Agent, and distinguishes provider exit from verified implementation.

## Explicit branch contract

For a fresh Codex edit/implement task with `delivery.branch` (MCP
`start_development_task(branch=..., base_branch=..., allow_push=false)`):

1. Existing project, mode, approval and machine gates run first.
2. The Agent validates the branch names, fetches exactly
   `refs/heads/<base_branch>` from the locally configured origin, and resolves
   the fetched commit through a task-specific temporary ref. No local base
   branch is reset or updated. The Agent creates a linked worktree in its
   locally managed state directory using the exact requested **new** branch.
3. A clean checkout, branch and base SHA are verified before starting Codex.
   The existing workspace-write sandbox remains in force; the engine is not
   asked to create/switch branches, commit or push. Session resume and engines
   without the verified Codex sandbox are not accepted by this lifecycle.
4. The Agent reads Git again before delivery. A moved HEAD, wrong branch,
   unreadable status, nonzero engine exit or zero real changes fails the task.
   A successful local change is not itself evidence of passing tests.
5. If local Git delivery is enabled, the Agent commits the changes in this
   worktree without switching branches. Push is only attempted under the
   existing explicit permission. Otherwise a no-push task retains its
   uncommitted changes; a push request is refused before execution.
6. The Gateway independently requires the proof on successful branched
   write results. Agents advertise lifecycle support in HELLO; the Gateway
   does not dispatch these tasks to older Agents. Deploy Gateway first when
   upgrading, then Agent (both require separate operator authorization).

Existing target branches, missing remote bases and conflicting worktrees fail
closed. Never reset, forcibly remove or silently reuse a worktree. All worktrees
are retained for operator review, including failed attempts; a new task needs a
new branch. Operators can remove a clean worktree explicitly after reviewing
it. Unbranched legacy tasks are unchanged; the pinned Worker analyze workflow
remains read-only, detached and separate.

## Events and evidence

Agent events use the existing TASK_LOG offsets with an optional, allowlisted
`lifecycle_event` field (separate from provider text). Gateway records them in
the existing mission timeline in the same transaction as the task log. The
terminal result includes `execution_lifecycle` with the verified branch/base,
change observation, ordered events, optional result commit and evidence status.
Use MCP `get_task_logs`, `get_task_result` and the existing mission timeline.

Opt-in local Agent settings (not MCP arguments):

- `CODEX_BRIDGE_AGENT_MISSION_WORKTREE_ROOT`: trusted local state directory,
  default `~/.local/state/codexbridge/mission-worktrees`; outside the active
  checkout, not writable by group/other.
- `CODEX_BRIDGE_AGENT_EXECUTION_EVIDENCE_PROJECTS`: comma-separated logical
  project IDs (default empty). Publication is independent of code push.
- `CODEX_BRIDGE_AGENT_EXECUTION_EVIDENCE_PUBLISHER`: absolute path to the
  operator-installed development-evidences publisher.py. Default unset.
- `CODEX_BRIDGE_AGENT_EVIDENCE_STATE_ROOT`: existing local evidence root.

For opted-in projects, a private local manifest records task/mission identity,
base SHA, branch, lifecycle and terminal state. The existing publisher
`enqueue --file` and `flush` paths receive a sanitized envelope; no prompt,
provider output, Git diff, host path or credentials are included. Only an exact
publisher ACK for this manifest counts as `published`; `queued`,
`enqueue_failed`, `publisher_error`, `unavailable` or `disabled` are distinct
from task success. Independent remote verification is still required. For
CodexBridge, MCP `list_execution_evidence(feature="execution-lifecycle")`
returns the correlated run/task IDs and publisher status.

## Verification

Unit and integration tests use actual temporary Git repositories, a local bare
origin and deterministic fake engines. They cover stale local base, preservation
of dirty active checkout, exact branch, no-push, existing branch, fetch failure,
zero changes, old Agent negotiation, result validation, mission events and
publisher ACK. The tests do not certify the live Codex CLI sandbox or deployment.

Operational acceptance after an authorized release: repeat the original
Ouroboros request using a fresh feature branch, no push; inspect Gateway and
Agent logs, MCP result, worktree and base SHA, and independently retrieve the
published manifest if enabled. Re-run Git Worker analyze acceptance as regression.

## Deploy by release ref (operator on devel3)

The single interface `scripts/codexbridge-deploy` uses the existing detached
Gateway and Agent release workers. No PR-specific profile is needed. It
selects an origin branch (fresh fetch) or exact local 40-character commit;
neither changes the active service worktree's branch. The first run requires
the last **verified deployed source commit** for each component, not the local
Agent release commit. Subsequent runs infer the base from the latest successful,
published unified receipt. The example below uses the known PR167 release:

```bash
cd /home/esteban/Sync/Projects/AI/CodexBridge
git switch development
git pull --ff-only origin development
BASE=d1d671184477b6bf7dfdb5820e9bf0c154fab55b
./scripts/codexbridge-deploy --target gateway --ref development --from-ref "$BASE"
./scripts/codexbridge-deploy --target agent --node devel3 --ref development --from-ref "$BASE"
```

Both commands default to check-only. Review the printed pinned `RELEASE_REF`
and use that SHA in place of `development` with `--apply` for an independently
authorized release (Gateway before Agent). Require `DEPLOY_STATE=success`
and `EVIDENCE=published` before proceeding; `already_current` means no
changes, no restart, and no new receipt. Resume interrupted jobs by ID:
`./scripts/codexbridge-deploy --target gateway --resume <DEPLOY_ID>` or
`./scripts/codexbridge-deploy --target agent --node devel3 --resume <DEPLOY_ID>`.
Use `--status` instead of `--resume` for read-only receipt inspection.
Reconcile outstanding jobs before a new apply. Service readiness is not proof
of Agent WebSocket connection or mission execution.

This interface is deliberately limited to Python-only forward releases on the
already authorized frida/devel3 installations, including new modules in
existing directories. Deletions, new directories, dependency, schema or deploy
configuration changes, divergent histories, dirty worktrees, and unrecognized
local module differences block rather than silently overwriting. Preserve the
active Agent branch and its previous commits; approval applies to deploying
the selected code, not changing the systemd/Codex configuration. Existing
non-runtime files and local service configuration are not deployed. A different
mission branch is requested through MCP `base_branch` and `branch`, not the
deploy command.
