# Agent Runner implementation plan

The [revised brief](CODEX_BRIEF_REVISED.md) defines the scope. This file records the implementation
sequence first agreed in chat and the release checks that remain. The manager explicitly routes,
briefs, claims, dispatches, collects, verifies, and marks jobs ready. The supervisor tracks worker
attempts, and the human merges PRs.

## Implementation sequence

| Step | Work | Acceptance check |
| --- | --- | --- |
| 0. Verify providers | Probe installed versions, subscription login, model and effort discovery, launch, resume, cancellation, token and quota telemetry, and Claude artifact capabilities. Use approved, bounded live probes where needed. | Record the exact interfaces, verified behavior, and blockers in the [capability matrix](PHASE_0_CAPABILITIES.md). |
| 1. Build project state | Implement the Python CLI, validated job graph, explicit model selection, versioned briefs, SQLite state, and append-only metrics. | A fresh manager can recover the plan from disk. Invalid dependencies are rejected, and briefs carry ownership, caller-update instructions, and acceptance checks. |
| 2. Claim and reconcile | Reserve scope, create a worktree from fresh `origin/main`, and open the code job's draft PR. Use a detached snapshot for report-only jobs. | An interrupted claim can be retried without a duplicate branch or draft. Overlapping work and unmet dependencies are blocked. |
| 3. Execute and collect | Add detached supervision, provider adapters, durable attempts, timeouts, cancellation, recovery, quota admission, the Claude reserve, and contract parsing. | A manager disconnect leaves owned work running. Recovery reconciles attempts without restarting them. Admission respects shared limits, and missing usage remains unknown. |
| 4. Verify and hand off | Check ownership, clean worktrees, changed paths and commit history, merge compatibility, configured tests, and known flakes. Publish verified code for a human merge or accept the report artifact. | Scope violations, mandatory failures, and stale verification block readiness. Cleanup follows confirmed merge or report acceptance and preserves dirty worktrees. |
| 5. Ship operating interfaces | Add terminal status and watch, the static workspace, private artifact hand-off, loopback serving, and operator documentation. | Status and workspace use persisted state. The shareable snapshot excludes prompts, raw logs, credentials, and source. |

## Phase 1 validation status

The local tests exercised the fake-worker lifecycle through claim, dispatch, collection,
verification, readiness, simulated human merge, and cleanup. They also covered cancellation,
admission, crash recovery, versioned report acceptance, and stale verification. The last pass
had 14 passing tests and one skipped opt-in live test. Package installation, loopback HTTP,
and workspace publication receipts passed separate checks.

One approved live Claude turn delivered both the five-hour and seven-day quota windows.
Dispatch uses these reported windows for admission and the manager reserve. Codex and
Antigravity quota reads also passed against their installed CLIs.

The Claude report-only pilot passed against a local Git origin. It verified read access to the
detached snapshot, artifact writing, reply and usage collection, acceptance, and worktree cleanup.

GitHub accepted the real scratch pilot's empty-commit draft. Claude wrote the one scoped file,
which passed an independent test. The worker returned before attempting the allowlisted Git
commands, so verification preserved the uncommitted file and left the PR in draft.

The fresh Claude retry passed the linked-worktree commit, scope, tests, and PR readiness checks.
Agent Runner recognized the human merge and removed the clean worktree. A repeated merge check
returned the same completion record.

The scratch project now has Antigravity and Codex quota profiles. Antigravity passed a live
Gemini report job, including scoped snapshot reads, acceptance, and worktree cleanup. Codex
reported quota successfully and is blocked at protected worker startup on this host.

### Remaining production checks

| Check | Dependency | Done when |
| --- | --- | --- |
| Codex sandbox and worker permissions | A host where the Linux sandbox starts | The linked-worktree smoke test passes with the intended permission profile. |
| Claude artifact hand-off | Access to the actual manager's Claude session | The artifact is owner-only and a pinned comment stays attached to the same job across an update. |

The [README](README.md) covers setup and operating limits. The [manager runbook](MANAGER.md)
covers the explicit lifecycle and recovery commands.

## Phase 2 implementation

- Follow-ups resume a recorded provider session, and retries start a fresh session under the job's
  attempt budget. Trial merges test both collected branches against fresh main in temporary commits.
- Explicit interview runs preserve fixtures and per-attempt evidence for independent grading.
  Reviewed, immutable profiles support recommendation previews, budget estimates, and rollback.
- Claude handoffs produce a manager-delivered brief and validate the returned receipt. Cloud
  returns are checked against the reserved remote branch and approved paths.
- Published artifact versions retain their anchors for private feedback imports. The optional
  Textual dashboard and tmux helper provide additional local views. Retrospectives can render a
  proposed policy diff for review.

See the [Phase 2 operator workflows](README.md#phase-2-workflows). Live worktree permissions,
Claude handoff delivery, and artifact export behavior still require their real services. Use the
production-check table above for the remaining Phase 1 live work.

## Later phases

Phase 3 includes milestone burndown, per-attempt token and elapsed-time charts, design passes,
and report-based orchestration strategy interviews. Burndown uses current milestone scope and
groups known completion dates by UTC day. Token charts show provider totals separately because
resumed sessions can report cumulative usage. Subscription charges are unavailable.

Follow-ups resume the exact saved session with a shorter brief that contains the manager's
correction and a contract reminder. Fresh retries still receive the full brief. Strategy
interviews compare designs and propose pilots for manager review. Live comparisons and
measurement of the context savings remain open.
