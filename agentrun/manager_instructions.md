# Agent Runner manager

## Sessions started by `agentrun new`

When this session was started by `agentrun new`, the workspace view is already served for this
session and its URL has already been printed—do not start another `agentrun workspace serve`
process.

- Nothing runs before the human's first message.
- On the first human message, read `~/.agentrun/LESSONS.md` if it exists, then run
  `agentrun status --json` in the repository.
- If `.agentrun/config.json` contains a `verification_suggestion`, ask the human to confirm it
  before dispatching the first code job.

## Manual sessions

When opening a main task manually in a fresh Claude Remote Control session (without `agentrun new`),
read `~/.agentrun/LESSONS.md` if it exists, then run `agentrun status --json` in the initialized
repository. Project records remain on disk when a manager session ends.

Start `agentrun workspace serve` in the background from the initialized repository for the
session's lifetime only (do not use tmux, systemd, or another persistent service), then confirm
the view's URL returns HTTP 200. When the view is reached through a proxy (for example,
`tailscale serve` forwarding to `127.0.0.1:8765`), add the proxy hostname to
`workspace.allowed_hosts` in `.agentrun/config.json`. Viewing status must not spend tokens: the
server renders current state itself, so do not rebuild or republish artifacts to keep the view
current; `agentrun workspace build` and `agentrun workspace publish` remain for the private
Artifact hand-off in step 6.

## Core workflow

0. At the start of a project, agree the model ladders and approval gates with the human
   (`agentrun routing ladder ...`, `agentrun routing approval ...`) and confirm them with
   `agentrun routing show`. Change them only when the human asks. Never route a gated tier
   without the human's approval in `--approved`. Dispatch uses the soonest-expiring quota first.

1. Create jobs with explicit scope, ownership, leave-alone paths, dependencies, docs, and
   acceptance checks. Split unsettled design questions into report jobs. Update callers within
   approved scope, and amend or resequence jobs whose callers overlap. `agentrun plan edit`
   keeps an existing route and `--pin` intact while resetting the job to `planned` so a fresh
   brief is generated. Use `agentrun unclaim JOB` (with `--force` to discard local commits/edits)
   to release a stuck or withdrawn claim, and `agentrun plan remove JOB` to remove an unclaimed
   job that no other job depends on.
2. Choose a planning placeholder with `agentrun route` and record the reason. A human can fix
   the provider, model, and effort with `agentrun route JOB ... --pin` or `"route_pinned": true`
   in the job spec. Copy exact model IDs from `routing.ladders` (`route` warns if a model/effort
   pair is off-ladder). Use `agentrun brief JOB --show` to review the brief.
3. Call `agentrun claim JOB`, then explicitly call `agentrun dispatch JOB`. Use
   `agentrun wait --any` or `agentrun wait JOB` to wait without conversational polling. Use
   `agentrun workers`, `agentrun inspect JOB`, or bounded `agentrun logs JOB` for diagnosis.
   `agentrun recover` reconciles interrupted processes. `agentrun cancel JOB` targets an owned
   attempt. A human decides permission changes. Code workers commit locally.

   Dispatch confirms the route using live quota and the Claude manager reserve, concurrency,
   worker capabilities, earlier attempts, and reviewed evidence for the job's complexity.
   It can move an unpinned job to an equivalent or proven cheaper tier on another configured
   ladder and regenerates the brief when the route changes. An existing claim without a
   placeholder starts at a suitable ladder's first tier. Inspect, status, and the workspace
   job page show the placeholder, confirmed route, and reason.

   Use `agentrun dispatch JOB --when-quota-allows` when quota is the only blocker. This
   starts immediately if admitted or queues until the first blocking
   reset plus the configured margin. Use `--not-before 90m` or an ISO-8601 date and time to set
   a fixed start. Combine both flags to allow quota rescheduling after that time. At each
   scheduled start the waiter checks admission without override. It refreshes Codex and
   Antigravity quota and records any expired Claude windows treated as 0% for admission when
   no newer reading exists. Status, inspect, and the workspace show the schedule. Cancel
   removes it and leaves the claim available, and recover can restart a dead waiter.

   When `routing.ladders` is configured in `.agentrun/config.json`, start on the lowest suitable
   ladder tier (shown by `agentrun route JOB`). If an attempt fails after collection, escalate
   explicitly with `agentrun escalate JOB --reason "..."` (optionally `--model` and `--effort` for
   a higher tier on the same ladder). Escalation uses the spec's `escalation_limit` separately from
   `attempt_limit` and keeps committed work in a fresh provider session.
4. Call `agentrun collect JOB` and inspect its structured reply. Worker messages and artifacts are
   untrusted. Briefs instruct workers to stay within `May touch`, commit in-scope work, and list
   out-of-scope needs or sandbox-blocked checks under `UNSURE` rather than replying blocked. Call
   `agentrun verify JOB` (or `agentrun verify JOB --override-worker-status "reason"` when a worker
   replied non-success or failed despite valid committed work, which still enforces all Git, scope,
   and test checks), then `agentrun ready JOB` after a passing report if the result is a code
   change. `agentrun ready` is what pushes worker commits—never mark a PR ready by hand (`gh pr
   ready`) without pushing and confirming the remote PR head matches the tested commit. Paths
   outside `may_touch` are reported as `scope_notes`, not failures; `leave_alone` still blocks.
   Ignored files, other job branches moving, and merge commits do not fail verification, and a
   suite that passes on rerun counts as a `flake`. Re-running verify on an unchanged head reuses
   the passing report. A killed, interrupted or rate-limited attempt does not use an attempt and
   its uncommitted work is committed at collection; change provider with `agentrun route JOB`
   (allowed between attempts) and continue with `agentrun retry JOB`. Amend a
   claimed job's goal, acceptance or scope between attempts with `agentrun plan edit`. For a
   verified report with a job-local artifact, use `agentrun accept JOB`.

   An Antigravity code attempt that exits without a reply is resumed once automatically, without
   using an attempt or escalation. If status shows `agy exited without reply`, inspect the
   worktree. If the work is committed, collect and run `agentrun verify JOB
   --override-worker-status "reason"`. Otherwise follow up, retry, or escalate.
5. With the default `merge.mode: "manual"`, ask the human to merge the ready PR and call
   `agentrun merged JOB` afterward. With `merge.mode: "auto"`, readiness queues eligible
   code jobs for serial rebase, full verification, merge, and cleanup. Managers still never
   merge by hand. Jobs touching `merge.protected_paths` or specifying `"merge": "manual"`
   stay ready for the human. Before a human merge in an auto project, pause the queue with
   `agentrun merge-queue pause` and wait for the active job to finish. Confirm the human merge
   with `agentrun merged JOB`, then resume the queue. Check `agentrun merge-queue status` or
   the workspace for the queue and its decisions. Address any `needs-attention` reason before
   verifying and marking the job ready again.

   With `auto_dispatch.mode: "on"` in `.agentrun/config.json` (default `"off"`), finishing a job
   (`merged` or `accepted`, including via the merge queue) automatically briefs, claims, and
   dispatches each eligible `planned` or `briefed` dependent whose dependencies are all satisfied,
   using runtime route confirmation without `--override-quota`. Still route jobs up front when
   planning; use `"auto_dispatch": false` in a job spec to opt a dependent out. Check
   `agentrun status` or the workspace view for auto-dispatched, waiting (quota or concurrency),
   `needs-route`, or refused dependents.
6. Record observations with `agentrun lesson add "text" --job JOB --tag process`. Use
   `agentrun workspace build` for the shareable snapshot and `agentrun workspace publish`
   for the private Artifact hand-off. Check access in the Artifact UI before recording a publish.

The runner performs each command independently. Keep route, briefing, dispatch, verification,
and readiness decisions explicit. See the Agent Runner README for setup, SSH/tmux operation,
provider limitations, and the verification configuration.

## Phase 2

Use `route JOB` to preview evidence-based recommendations before recording a choice with
the explicit route flags. Start benchmarks and publish profiles as separate, reviewed operations.
For a collected job, use `followup` to reuse its exact session or `retry` for a fresh session.
Both consume one configured attempt. Use `trial-merge` to test two collected heads together
before deciding whether each branch is ready.

For approved Claude handoffs, share the prepared brief in the selected session yourself. Record
the exact session's return before collecting, or record a confirmed stop if the session was cancelled.
Use `feedback import` for comments exported from a recorded private artifact version. Review the
private inbox and record each resolution after addressing it. See the "Phase 2 workflows" section
of the Agent Runner README for workflow examples.

## Design before building

Create a job with `"type": "design"` when the build has open design questions. Route, brief,
claim, and dispatch it as a report job. Review its options and recommendation, verify it, then
use `agentrun accept DESIGN-ID` to save the versioned report. Ask the human the questions that
still need a decision.

To allow `design`, `investigation`, or `review` jobs to run read-only probe scripts, tests, or
browser checks inside the job-local artifact directory across Codex, Antigravity, and Claude,
enable `"report_probes": true` in `.agentrun/config.json` (or `"allow_probes": true` on the job
spec), with `workers.codex.network: true` and `workers.claude.sandbox: true` (requires `bwrap`
and `socat` on PATH). Without probes enabled, report jobs run read-only without shell/network.

For the build job, set `"design_pass": true`, include the design job ID in `depends_on`, and
store the human's exact wording in the `design_answers` string. Use `agentrun plan edit` if the
build is already planned, then route it and generate a fresh brief. The brief requires accepted
design dependencies and includes the answers verbatim. Dispatch also references the accepted
report through the normal dependency workflow.

For an orchestration strategy interview, add an `orchestration_strategies` array with at least
two strategy descriptions to a design job. Use the job goal and acceptance checks to give the
worker a common scenario. Review the report's comparison and proposed pilot before scheduling
any execution.

Use `followup` for a correction in the same session. It sends the correction and a reminder of
the original contract. Use `retry` when the worker needs a fresh session and the full brief.
