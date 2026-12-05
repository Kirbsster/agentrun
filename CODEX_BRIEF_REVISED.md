# Brief for Codex: build `agentrun`, a deterministic runner a manager Claude session uses to task Claude, Codex and Gemini

## Goal

Build a Python package and CLI, `agentrun`. A **manager Claude session** uses it to plan a large
software goal, split it into clean jobs, hand each job to the best-suited worker (Claude
worker session or subagent, Codex CLI or Gemini `agy` CLI), track the jobs and verify the results. The human talks
only to the manager. Everything that can be deterministic lives in `agentrun`, so the manager
spends its tokens on judgement: design, review and decisions.

The aim is to get the most out of the human's **total quota across the three platforms**:
- few, well-specified jobs;
- no piecemeal back-and-forth;
- each job matched to the model and effort level that suit it;
- token consumption of every observable call recorded, with missing telemetry explicitly labelled;
- optimise verified work per unit of subscription allowance, total tokens and elapsed time, including manager overhead and retries.

Expect iteration. Validate provider interfaces in phase 0, then build a working minimum in phase 1.
Keep tunable policies (routing, effort levels, budgets, flaky tests, reply contract) in config,
not in code; enforce safety and state invariants independently of configuration.

The manager retains explicit control of route, brief, claim, dispatch, collect, verify and ready.
Do not replace this workflow with an autonomous run-all lifecycle or automatic dispatch of the
job graph. Each command should do its own deterministic work and return a terse result. The
manager decides when to invoke the next step, request a correction, escalate or ask the human.

## What the manager needs, learned from a long run with this exact setup

These come from a real multi-day project: a CAD library refactor done in staged PRs, with Claude
as player-manager and Codex and Gemini taking jobs from a job board. Treat them as requirements.

1. **Clean job boundaries beat clever coordination.**
   - Every job states:
     - its scope;
     - the files or areas it may touch;
     - a **leave alone** list (what a parallel job owns);
     - the docs it must read first;
     - its acceptance tests.
   - Two parallel jobs must not both edit one shared file such as a changelog or status table.
     Workers write their status to their own file, and the manager merges status into shared docs.
2. **Say "update every call site".** A first pass broke 25 tests because the brief said "don't
   touch file X" when X held callers of the changed API. Briefs need explicit "do not restructure
   outside the job, but DO update every caller". This is not permission to override another job's
   ownership: discover caller overlap before dispatch where possible; otherwise stop and request
   a scope amendment or resequencing. Check actual changed paths at verification, including renames.
3. **Design pass, then build.** For jobs with open design questions:
   - the worker first writes a short design doc (questions, options, recommendation) and no code;
   - the manager puts only the genuinely open questions to the human;
   - the build brief then carries the human's answers verbatim.

   This cost one cheap pass and saved a wrong build.
4. **One code-changing job, one branch, one PR, based on main. Never stack.**
   - A code-changing job claims its work with an empty commit and a draft PR titled `<JOB-ID>: …`.
   - Design-only, investigation and review jobs use isolated read-only snapshots or worktrees and
     job-local artifacts; they do not need empty commits or PRs unless explicitly requested.
   - Dependencies requiring code changes must be merged into main before a dependent job is
     claimed. Artifact-only dependencies may be satisfied by an accepted, versioned report.
   - The human merges, one PR at a time. The runner must never merge and never push to main.
5. **The worker's reply is a contract.**
   - The final reply is at most 4 lines: `COMMITS|PR`, `STATUS`, `TESTS` (counts per suite) and
     `UNSURE`.
   - Longer detail goes in files (PR body, design doc, a JSON report).
   - The runner parses and validates the reply and stores it. The manager reads the parsed
     summary, not raw logs.
6. **The manager verifies; it doesn't trust.** After every worker finishes, the runner:
   - checks the worktree is clean, the commits are on the right branch, and the actual diff
     respects approved scope; explicitly allow configured generated artifacts, without deleting
     unexpected files or ignoring tracked changes;
   - runs `git merge-tree` against fresh `origin/main` and relevant open job branches, caching
     results by exact commit IDs and merge base; use all open branches when relevance cannot
     safely be established. A clean textual merge is not proof of semantic compatibility;
   - runs configured verification profiles (fast, standard, full), with repository-defined
     commands and environment variables. Always enforce mandatory merge checks, even when a
     lighter profile is selected;
   - reruns failures alone. A failure that passes N/N alone, and is on the repo's known-flaky
     list, is reported as a flake, not a failure. A failure off the list is a real failure, even
     if it passes on rerun.
   - optionally builds a throwaway trial merge of two open branches and runs the fast suite on
     it.
   - records the tested commit, base commit, verification profile and test environment; invalidates
     affected results after a rebase, amendment or base change. Distinguish pre-existing baseline
     failures, new failures, flakes and infrastructure errors; never silently waive a mandatory check.
   - independent LLM review is risk-based and explicitly requested by the manager, not automatic.
7. **Worktrees are the unit of isolation.**
   - Create them as `<agent>/<job>` branches from fresh `origin/main` in a sibling folder.
   - Remove code-job worktrees only after confirmed PR merge (including squash/rebase merges),
     or explicit human-approved abandonment; remove report-only worktrees after acceptance.
   - Preserve uncommitted changes and job artifacts. Worktrees are not security sandboxes.
   - Never stash, reset, clean or force-push anything the runner didn't create.
   - A worker that lands second rebases its own branch.
8. **The platforms differ in ways that matter.**
   - The examples below are observations from the previous run, not verified portable contracts.
     Phase 0 must probe installed versions, help, authentication, actual model IDs and permissions.
     Use least-privilege supported flags by default; broad permission bypasses and Git metadata
     access require explicit human-approved profiles, never automatic fallback.
   - Local workers produce artifacts and local commits; the runner alone pushes and manages PRs.
     Remote/cloud workers that must publish themselves are an explicit exception, with recorded
     branch and permission constraints. No worker pushes to main or merges.
   - **Codex CLI.** Launched as follows; the flags must come before the `resume` subcommand:
     ```
     codex exec -C <worktree> --approve-for-me --add-dir <main-repo>/.git \
       -o <last-message-file> "<brief>" < /dev/null
     codex exec -C <worktree> --approve-for-me --add-dir <main-repo>/.git \
       -o <file> resume <SESSION_ID> "<follow-up>"
     ```
     - `--sandbox` conflicts with `--approve-for-me`.
     - Codex runs without network, so it commits locally and the runner pushes and opens the PR.
     - The model is set with `-m` or `~/.codex/config.toml` (for example `gpt-6.2-sol`).
   - **Gemini (`agy`).** Launched from the worktree:
     ```
     agy -p "<brief>" --model <id> --dangerously-skip-permissions --effort <level> \
       --print-timeout 4h
     ```
     - A follow-up uses `agy -c -p "<message>"`.
     - Gemini had network access in the previous run; use runner-owned publication for local jobs.
     - `agy models` lists the model IDs (for example `gemini-4-neon-high`).
   - **Claude.** The manager can hand a job to a **separate Claude session**, not only to a
     subagent inside its own context. Support all three, chosen per job in config:
     - a headless run in the job's worktree: `claude -p "<brief>" --model <id>
       --output-format json` (use `--resume <session-id>` for follow-ups). Its JSON result
       carries the session ID and the token usage, so the runner can record both.
     - another interactive or Remote Control session on this machine. The manager reaches it
       with its own `ListAgents`/`SendMessage` tools. The runner prepares the brief file and
       records the hand-off; the manager sends the message.
     - a cloud session (the manager's remote/scheduled-agent tools), for jobs that should push
       their own branch.

     A separate session keeps the manager's context small. Use it for eligible jobs that need
     no conversation with the manager: design passes, cross-cutting changes with a settled
     design, reviews of another worker's PR. Subagents are for quick lookups only.
   - The host may deny launching another agent or deleting a worktree until the human allows it.
     The runner must surface a denied action as a clear "needs human: run `<command>`" item, never
     retry it silently or work around it.
9. **Run in the background; never make the manager LLM poll.**
   - Worker runs are long (10 minutes to 2 hours). A persistent local supervisor manages detached
     process groups, attempt IDs, PID identity, session IDs, exit status and log paths. It survives
     SSH disconnects and manager restarts; recover/reconcile after supervisor or host failure,
     without assuming interrupted jobs can resume or blindly relaunching them.
   - Support dynamic worker counts, including multiple workers of one provider and separate Claude
     workers alongside the manager. Enforce configurable global, account and project concurrency.
   - `agentrun wait` blocks for a completion event; status queries read persistent state only.
     Deterministic monitoring and quota refreshes are allowed. No automatic manager wake-up claim
     unless the installed integration supports it.
   - Track cancellation, timeouts, rate limits, permission blocks and last activity. Cancel the
     owned process group safely, never an unrelated recycled PID. Preserve results and logs.
   - The supervisor manages execution only; the manager retains the explicit lifecycle commands.
10. **Attribution and permissions are per platform and configurable.** Examples:
    - Codex commit trailers: `Co-Authored-By: Codex <noreply@openai.com>`.
    - Gemini PR footers: "Generated by Gemini …, coordinated by Claude Code".
    - The manager's own trailers come from its session.

    The runner fills these in from config. It never includes the user's personal details in
    requests to outside services.
11. **Each main task starts in a fresh Claude Remote Control session.** All state must live on
    disk in the project, so a new manager can run `agentrun status` and carry on: the job graph,
    every brief sent, every reply, verification results and quota snapshots. Write a short
    `MANAGER.md` (instructions the manager loads) that explains the workflow and the commands.

## Routing: capability-first model selection

Assume sufficiently capable frontier models across Claude, Codex and Gemini can undertake most
engineering jobs. Do not hardcode providers as specialists. Consider a smaller model or lower
reasoning effort on **every** routing decision; do not blindly choose the smallest model first.
Provider-specific preferences require measured evidence, tool requirements, availability or quota
constraints. The manager may complete trivial work directly when delegation overhead is greater
than its likely benefit.

Classify jobs independently by reasoning complexity, scope/context size, ambiguity, risk,
verifiability and independence. File count measures scope, not difficulty. Use configurable
complexity bands as initial guidance:

| Level | Description | Example |
| --- | --- | --- |
| L1 | Routine, explicit | Formatting, documentation |
| L2 | Bounded, clear acceptance | Function, local bug, unit tests |
| L3 | Multi-component engineering | API change, module refactor |
| L4 | Advanced reasoning or integration | Geometry algorithms, cross-cutting changes |
| L5 | Architectural, consequential | Subsystem design, unresolved interfaces |

Retain job categories from the previous run (architecture, independent review, mechanical
refactor, bounded feature/API cleanup, design-only analysis, flaky/browser investigation,
documentation). These are benchmark strata and job descriptors, not provider assignments.
A 60-file mechanical refactor may suit a small model; a ten-line numerical change may not.

Routing filters candidates by availability, model capability, required tools, permission profile,
quota headroom, scope ownership and dependencies. Rank eligible model/effort configurations by
expected verified success, tokens, elapsed time, rework and quota pressure. Prefer lower resource
use among similarly capable candidates. Use conservative defaults when interview evidence is sparse;
show the reason, evidence version, uncertainty, alternatives and why a cheaper model was rejected.
Do not treat scores as calibrated success probabilities unless supported by data. The manager
explicitly approves or overrides the recommendation before dispatch; log overrides.

Each job has configurable soft token budget, runtime limit, attempt and escalation limits, and
verification profile. Enforce runtime and concurrency limits; token thresholds are advisory unless
reliable live telemetry and supported cancellation make enforcement possible. Never silently switch
to paid API usage. On failure, return a concise diagnosis and recommendation to the manager;
do not automatically escalate or dispatch another worker.

## Separate model interviews

Provide a manually initiated, versioned benchmark subsystem, separate from normal development.
Run it occasionally, for example after a new model or CLI release. Do not continuously benchmark
or automatically learn routing weights from operational jobs. Operational data is observational
and subject to task-selection bias; use it for retrospectives and human-approved policy proposals.

- Discover eligible model IDs and effort settings from installed adapters where supported; record
  provider, exact resolved model, effort, CLI version, permissions and benchmark version.
- Use controlled tasks across complexity levels and categories, including code comprehension,
  implementation, debugging, numerical/geometry work, testing and architecture. Start with a small
  screening suite (for example 15 tasks), then repeat selected configurations. Make suite size,
  repeats, runtime, concurrency and quota budgets configurable.
- Use identical repository snapshots, specifications, dependencies, tool permissions and fresh
  sessions; isolate attempts and keep held-out acceptance tests outside worker access. Record
  cache conditions where observable. For design tasks use a fixed rubric and explicit human or
  independent review where deterministic scoring is insufficient.
- Measure weighted acceptance accuracy, mandatory-test pass/fail, first-pass success, input/output
  tokens (cached and reasoning breakdowns where available), elapsed time to validated result and
  quota usage where attributable. Include failed attempts and timeouts. Record sample sizes and
  uncertainty; missing metrics remain unknown, not zero. Tokenisers differ between providers.
- Publish versioned profiles explicitly after review; the router reads the selected published
  profile only. Keep old versions and permit rollback. No normal development run modifies them.
- Report tokens and time per successful task as aggregate measures (total consumption divided by
  successes), not just successful-run averages. Include rework/escalation costs in strategy tests.
- Later, run a separate architecture interview comparing single agents, context refresh, isolated
  delegation, parallel workers and escalation on identical tasks. Include manager, review and
  integration tokens and elapsed time; do not assume multi-agent execution is cheaper.

Commands: `agentrun interview list`, `interview run --all|--model <id>|--new-models`,
`interview results`, `interview compare`, `interview publish`. The human starts and publishes
interviews explicitly. Benchmark artifacts and profiles are separate from project operational logs.

## Performance metrics and lessons learned

The runner records how well the approach works, so the human and the manager can change it with
evidence. Record everything as append-only JSON lines in `.agentrun/metrics/`. One record per
event (dispatch, return, follow-up, verify, PR ready, merge), each with job ID, platform, model
and effort. Derive the rest from those records:

- **Per job:**
  - tokens in and out, cached input and reasoning breakdowns where reported; preserve provider
    semantics to avoid double-counting. Record each attempt and follow-up separately, with source
    and measurement status; quota deltas are not attributed to a job when concurrent or external
    account activity makes that unreliable;
  - wall time per phase: queued, running, verifying, waiting for review, waiting for merge;
  - follow-ups needed and why (failed tests, missed scope, wrong design, conflict);
  - first-pass result: tests passing on first return, and whether the brief's acceptance tests
    held;
  - scope adherence: files touched outside `may-touch`, or anything on the `leave-alone` list;
  - review findings the manager raised; rebase or conflict count; size of the diff;
  - resolved model/effort, CLI version, interview profile version, routing reasons and overrides.
- **Per platform, model and job type:** cost per merged job, first-pass success rate, mean
  follow-ups, mean wall time, and how often the manager had to fix work by hand.
- **Manager overhead:** the manager's own tokens spent on briefing, verifying and reviewing each
  job, so the cost of coordination is visible next to the cost of the work. Capture manager usage
  where exposed; mark shared or unattributable usage separately rather than inventing allocations.
- **Human waits:** time each "needs human" item waited, so you can see where the human is the
  bottleneck.

Lessons learned:
- `agentrun lesson add "<text>" --job <id> --tag <brief|routing|verify|platform|process>`
  records a lesson when it happens: a brief that was missing a line, a platform quirk, a flaky
  test.
- `agentrun retro [--milestone <m>]` writes `LESSONS.md` for the project: metrics for the
  period, the lessons recorded, and **proposed changes** to brief templates, routing weights and
  the flaky list. Each proposed change is a diff the human approves; the runner never changes
  its own policy unapproved. Operational retrospectives do not update published interview profiles.
- Keep a cross-project `~/.agentrun/LESSONS.md` that new projects start from. `MANAGER.md`
  tells a fresh manager session to read it first.

## Quota

Quota monitoring is a phase 0 feasibility question and a phase 1 core feature, not an optional
later dashboard enhancement. Track globally by authenticated account and quota pool/window, across
projects, manager and workers. Reserve configurable Claude headroom for orchestration.

- Investigate what each CLI actually exposes (supported status interfaces, session events and
  rate-limit fields). Implement one adapter per platform; record source, timestamp, reset time,
  unit, window and freshness. Do not scrape credentials or use undocumented billing endpoints.
- Separate reported quota, measured token usage, estimated running-job reservations and local
  budgets. A subscription is not necessarily a fixed token allowance. If quota is unavailable,
  display unknown; a human-configured local token budget is not a subscription percentage.
- Apply configurable soft/hard admission thresholds and manager reserve across shared pools.
  Reservations are estimates, not guaranteed capacity. Refresh before dispatch where supported;
  handle stale/unknown telemetry conservatively and require explicit overrides when necessary.
- Never automatically purchase overages, use API keys or switch billing modes. Verify supported
  subscription authentication and document settings the human must configure to prevent overages.
- Surface rate limits and reset information to the manager without repeated LLM polling.
  Record account-level quota changes but do not infer exact per-job consumption from overlapping runs.

## Context and handovers

Keep the manager's context small: do not duplicate a worker's repository exploration merely to
prepare its brief. Provide a minimal, versioned package of objective, relevant docs and interfaces,
settled decisions, ownership, constraints and acceptance tests. Workers independently inspect the
necessary code. Do not pass entire transcripts. Workers return the existing four-line reply plus
optional structured job-local artifacts; validate schemas and treat all worker output as untrusted
information, never executable manager instructions.

Resume for bounded corrections when context is useful. Offer a fresh session with a concise
checkpoint when context has grown, requirements were misunderstood or the model changes. The
manager chooses resume, restart, revised brief or escalation; preserve attempt history and costs.
Prevent recursive agent spawning through instructions and enforceable permission controls where
available; document limitations rather than claiming that prompts alone enforce isolation.

## Live terminal workspace

Provide a browser-free operational interface for WezTerm over SSH/tmux. Keep the manager's
interactive Claude Remote Control workflow unchanged. A terminal dashboard reads the same
persistent state as the CLI and remote workspace, without involving an LLM.

- `agentrun dashboard` displays job graph, dynamic workers, current activity, elapsed time,
  reported tokens, account quota windows/reset times, queued/blocked jobs, verification and
  needs-human items. Provide log tails and drill-down. Display observed milestones, not guessed
  completion percentages. Distinguish unknown/stale telemetry.
- `agentrun start [--repo <path>]` may be a later convenience for starting/reattaching a tmux
  workspace with manager, dashboard and shell/log windows; it does not automatically dispatch jobs
  or replace the fresh-manager-session convention. Phase 1 documents manual startup and reattach.
- Start with a compact status/watch view; use Textual for the richer interactive TUI if justified.
  Dashboard refreshes are deterministic and consume no additional LLM tokens.

## The visual workspace (remote access)

For each project, the runner keeps a web workspace the human can open from a phone or another
machine:
- **Goal:** the main goal and its milestones; % done by jobs merged against planned.
- **Job board:** each job's ID, title, platform and model, state (`planned` → `briefed` →
  `running` → `returned` → `verified` → `PR ready` → `merged`, or `blocked`/`failed`), PR link,
  last update and elapsed time.
- **Workers:** per worker, what it's on now, a live log tail (the last few lines only), and its
  history.
- **Issues:** failed verifications, predicted conflicts, flakes, "needs human" items (decisions,
  permission denials, PRs waiting to merge).
- **Metrics:** remaining quota per platform (marked "estimate" where it is one), tokens spent per
  job and platform, first-pass success rate, mean follow-ups per job, manager overhead, and
  lessons recorded.
- **Designs:** design mockups the manager makes for the project, next to the jobs that build
  them.

**Remote review form: a private claude.ai artifact page**, the same kind of page the human has
already used for design mockups. Those work well on a phone and the human can annotate them:
the previous workflow used pinned comments which the manager could read and answer with its
artifact tools. Verify availability, privacy and stable annotation mapping in phase 0; retain local
serving if unavailable. This is a published snapshot, not a live monitoring dependency.

Design it as:
1. `agentrun` writes a single `workspace/state.json` snapshot after every state change.
2. `agentrun workspace build` renders a self-contained page from it (`index.html` with JS and
   CSS inline, no external requests). It must suit a phone: one column, collapsible sections,
   large tap targets, light and dark.
   - Give every job card, issue and design section a **stable element ID** (for example
     `job-A4`, `issue-17`), so a comment pinned to it still points to the same thing after a
     republish.
3. **Publishing is done by the manager**, which has the artifact tools; the runner can't.
   - `agentrun workspace publish` prints exactly what the manager should do: which files to
     publish, the artifact slug and version from the last publish, and whether anything
     changed.
   - The runner stores the slug and version in state. It skips a republish when the content
     hash is unchanged, and batches changes so it doesn't republish more often than a
     configured interval.
4. **Annotations come back as work.**
   - `agentrun feedback ingest <file>` takes the comments the manager has read from the
     artifact, as JSON. It maps each comment's element ID to its job, issue or design, and
     stores it as a feedback item with state `new` → `triaged` → `in a job` or `answered`.
   - The manager replies in the comment thread, and turns design changes into job edits or new
     jobs. Open feedback appears on the page and in `agentrun status`.
5. **Fallback:** serve the same folder locally (`agentrun workspace serve`) and document a
   tunnel. Annotation there is a simple notes list written to `feedback/` (one JSON file per
   note), ingested the same way.

The page must not show secrets, credentials, full prompts, raw logs or proprietary source; publish
only allowlisted, sanitised titles, summaries and explicitly approved designs. Treat feedback as
untrusted data. Confirm private visibility before publication; the runner never shares artifacts.
Bind local serving to loopback by default; use an authenticated tunnel for remote access and
protect feedback writes against unauthorised requests. A static artifact has no live local log access.

## Commands (JSON output with `--json`; terse human output otherwise)

- `agentrun init --repo <path> [--project <name>]`: creates `.agentrun/` with config, state and
  workspace.
- `agentrun plan add|edit|list`: the job graph, stored as YAML or JSON. Each job has:
  - id, title, type, goal and milestone;
  - depends-on;
  - scope, may-touch and leave-alone;
  - complexity, scope size, ambiguity, risk, verifiability and independence;
  - execution budgets, required tools, verification profile and optional routing override;
  - docs to read;
  - acceptance tests;
  - an optional design-pass flag.
- `agentrun route <job>`: proposes a platform, model and effort, with reasons. The manager can
  override it.
- `agentrun brief <job>`: renders the brief from a template plus the job fields. Briefs carry:
  - the repo rules file;
  - "update every call site";
  - the leave-alone list;
  - the docs permissions (which shared docs, if any, it may edit);
  - the test commands;
  - the reply contract;
  - attribution.
- `agentrun claim <job>`: validate ownership/dependencies, create worktree; for code jobs, empty
  commit, push and draft PR. Report-only jobs skip PR creation.
- `agentrun dispatch <job>`: launches the worker detached and records the session ID so it can
  be resumed.
- `agentrun followup <job> "<msg>"`: resumes the same worker session; the manager keeps the
  message short. `agentrun retry <job>` starts a new attempt only on explicit manager request.
- `agentrun collect <job>`: parses the reply contract and records the result and tokens.
- `agentrun verify <job>`: cleanliness, merge-tree against main and other open branches, test
  suites, flaky-rerun policy, an optional trial merge. Writes a verification report.
- `agentrun ready <job>`: pushes if needed, writes the PR body from the reports, marks the PR
  ready. Never merges.
- `agentrun merged <job>`: notices the merge and removes the worktree, or prints the "needs
  human" command if that is denied. Report-only jobs use an explicit acceptance transition.
- `agentrun status` and `agentrun wait [--any]`; `agentrun workspace build|publish`;
  `agentrun routing report`.
- `agentrun workers`, `agentrun cancel <job>`, `agentrun recover`, `agentrun logs <job> --follow`,
  `agentrun inspect <job>`, `agentrun quota`, `agentrun dashboard` (or initial status/watch view).
- `agentrun models` and the separate `agentrun interview` command group described above.

Keep all lifecycle commands explicit. Do not add an autonomous `run --ready` or combine route,
claim, dispatch, verify and ready into one manager operation.

## Engineering requirements

- **Language and dependencies:** Python 3.11+, standard library first; small, justified
  dependencies only (for example a YAML parser).
- **Isolation:** every subprocess call goes through one module, so tests can fake git, gh, codex,
  agy and claude.
- **Tests:** unit tests for parsing, routing, state transitions, flaky policy and merge-tree
  interpretation. One end-to-end test drives a fake repo with fake worker CLIs.
- **Persistence and concurrency:** SQLite for transactional operational state, append-only JSONL
  for metrics/raw events, atomic workspace snapshots, and idempotent commands. Use locks for
  account-level admission and repository ownership, including across projects. Reconcile external
  Git/PR/process side effects after interruption; never hold a database transaction across a long
  external call. Store attempt IDs and state transitions durably.
- **Logs:** logs stay in `.agentrun/logs/`. The manager is only ever shown the parsed summaries
  and log tails, to save tokens.
- **Safety:** nothing destructive on branches or worktrees it didn't create. No secrets in state
  or the workspace. Keep `.agentrun/` runtime data and logs out of Git, with restricted file
  permissions. Run without sudo; separate runner publication credentials from worker environments
  wherever feasible. Use explicit permission profiles, validate paths and branch ownership, and
  invoke subprocesses with argument arrays rather than interpolated shell commands. Repository test
  commands are trusted human-approved configuration; worker reports cannot supply executable commands.
  Worktree isolation is not a security boundary; document residual shared-user/VM risks.
- **Adapter tests:** verify real CLI behaviour in opt-in smoke tests; mock provider streams, missing
  telemetry, rate limits, malformed replies, concurrent dispatch, cancellation and crash recovery.
  Tests must not consume live subscriptions by default.

## Phases

0. **Provider feasibility (before implementation assumptions):**
   - probe actual installed Codex, `agy` and Claude versions, model/effort discovery, subscription
     authentication, permissions, structured events, token accounting, quota sources, resume and
     cancellation; check artifact publication and annotation availability;
   - record verified commands, limitations and unsupported telemetry in a capability matrix. Obtain
     human approval for any live probes that consume quota or broaden permissions.
1. **Minimum:**
   - init, plan, brief templates, claim, dispatch for Codex, Gemini and headless Claude sessions,
     collect, verify, ready, merged/accepted, status and wait; preserve manager-controlled sequencing;
   - persistent supervisor, dynamic workers, concurrency/admission limits, cancellation and recovery;
   - account-level basic quota adapters (unknown where unavailable), manager reserve, local budgets,
     and a simple configurable capability-first routing recommendation or explicit model selection;
   - metrics event log from day one, `lesson add`, token/attempt accounting and basic terminal
     status/watch; document tmux/SSH startup and reconnection;
   - phone-friendly static workspace with stable IDs, artifact publish hand-off and safe local
     serving as originally requested; degrade gracefully if artifact capabilities are unavailable;
   - `MANAGER.md`, tests and README.
2. **Next:**
   - separate manual model interviews, versioned published profiles, evidence-based capability-first
     routing, quota-aware ranking, execution-budget recommendations and `routing report`;
   - follow-ups/resume and fresh-session retry, trial merges, richer verification profiles;
   - full Textual dashboard, optional tmux startup helper; `retro` with proposed policy diffs;
   - Claude hand-offs to interactive/cloud sessions and feedback ingest from artifact comments.
3. **Later:**
   - architecture interviews comparing orchestration strategies; design-pass workflow helpers;
     milestone burndown, per-job cost charts and context optimisation.

Deliver phase 0 findings and phase 1 working end to end, with tests and a README. Do not silently
expand phase 1 into autonomous orchestration or continuous benchmarking. List phase 2 items found
harder than expected, platform facts that could not be verified (quota sources especially), and
any residual safety or recovery limitations. Preserve the real-run observations above as evidence,
not as immutable provider routing rules.
