# Agent Runner

Agent Runner is a Python 3.11+ CLI for a manager that controls job planning and execution
explicitly. The current Phase 1 increment supports project initialization, job plans, explicit
model selection, versioned briefs, job claims, detached workers, verification, human merge
observation, subscription quota capture, and a static workspace.
See [Phase 0 findings](PHASE_0_CAPABILITIES.md) for the tested provider interfaces.

## Quick start

### 1. One-time machine setup

Install `agentrun` globally with `uv` so the bare `agentrun` command is available in every project:

```sh
uv tool install git+https://github.com/Kirbsster/agentrun
```

Upgrade later with:

```sh
uv tool upgrade agentrun
```

For `uv`-based projects that want a pinned per-project version, you can optionally add it as a dev
dependency with `uv add --dev git+https://github.com/Kirbsster/agentrun`.

Optionally add a `project_defaults` block to your shared
`${XDG_STATE_HOME:-$HOME/.local/state}/agentrun/policy.json` so newly initialized projects receive
your machine defaults automatically:

```json
{
  "project_defaults": {
    "workspace": {
      "allowed_hosts": ["vm.tail5f5fd0.ts.net"],
      "port_range": [8765, 8799]
    },
    "workers": {
      "claude": {"account": "pilot", "subscription_only": true},
      "codex": {"account": "codex", "subscription_only": true},
      "agy": {"account": "agy", "subscription_only": true}
    },
    "routing": {
      "ladders": {
        "agy": [
          {"model": "gemini-4-neon-low", "effort": "low"},
          {"model": "gemini-4-neon-medium", "effort": "medium"},
          {"model": "gemini-4-neon-high", "effort": "high"}
        ],
        "codex": [
          {"model": "gpt-6.2-sol", "effort": "low"},
          {"model": "gpt-6.2-sol", "effort": "medium"},
          {"model": "gpt-6.2-sol", "effort": "high"}
        ]
      }
    }
  }
}
```

Supported `project_defaults` keys:

- `workspace.allowed_hosts`: list of nonempty hostnames allowed to reach the local workspace view.
- `workspace.port_range`: ascending `[start, end]` port pair (default `[8765, 8799]`).
- `workers`: map of provider (`claude`, `codex`, `agy`) to worker profile (`account` alias and
  `subscription_only` boolean).
- `routing.ladders`: map of provider to ordered `{"model", "effort"}` tiers, lowest first.

If `~/.claude/settings.json` (or `$CLAUDE_CONFIG_DIR/settings.json`, or a project
`.claude/settings.json` / `.claude/settings.local.json`) already defines a `statusLine`,
`agentrun new` leaves it alone. Otherwise it attaches the quota status-line receiver automatically.

### 2. Start a session in any project

```sh
cd PROJECT && agentrun new SESSIONNAME claude
```

`agentrun new` initializes the repository if needed, starts a session-owned workspace view on a
stable per-project port, prints its URLs, and launches an interactive foreground Claude manager
session with Remote Control enabled and the packaged manager instructions loaded:

- Local URL: `http://127.0.0.1:PORT/`
- Tailscale URL: `agentrun new` automatically creates a missing HTTPS mapping for the project's
  stable port and prints `Mapped tailscale serve: https://HOST:PORT`. It probes new and existing
  mappings, then reports HTTP 200 or prints a warning. The mapping persists between sessions.
- The session waits for your first message before running anything.
- When Claude exits, the session-owned workspace view stops automatically.
- If initialization recorded a `verification_suggestion` in `.agentrun/config.json`, the manager
  asks you to confirm it before dispatching the first code job.

Options for `agentrun new`:

- `--repo REPO`: target repository path (defaults to the current working directory).
- `--no-remote-control`: start Claude without `--remote-control`.
- `--no-statusline`: skip attaching the automatic Claude quota status-line override.
- `--no-proxy-setup`: print the one-time setup command for a missing mapping so you can run it yourself.

Inspect the packaged manager instructions at any time with `agentrun manager instructions`.
`agentrun tmux --name my-project` remains available as an optional terminal workflow.

### 3. Troubleshooting

- **Busy port (`address in use` / no free port in range):** stop the process using the project's
  port, or set `workspace.port` or widen `workspace.port_range` in `.agentrun/config.json`.
- **Proxy warnings.** If checking, creating, or probing the mapping fails, `agentrun new` prints a
  warning and still starts locally. If setup fails because of permissions, run the printed
  `tailscale serve --bg --https=PORT http://127.0.0.1:PORT` command with `sudo`, or have an
  administrator run `sudo tailscale set --operator="$USER"` from your shell to grant your user
  permission, then retry. Inspect `tailscale serve status` to diagnose a conflict.
- **Releasing a port assignment:** per-project port assignments are persisted in
  `${XDG_STATE_HOME:-$HOME/.local/state}/agentrun/session_ports.json` (under `hosts.<hostname>`).
  Remove a repository's entry from that file to release its assigned port.
- **Unsupported providers:** `agentrun new` currently supports only `claude` as the manager
  provider; passing another provider exits with an error.

## Manual session

Install with `python3 -m pip install -e .` in a virtual environment, or use
`python3 -m agentrun` from this checkout.

```sh
agentrun init --repo /path/to/target --project Demo
agentrun plan --repo /path/to/target add job.json
agentrun brief A1 --repo /path/to/target --show
agentrun claim A1 --repo /path/to/target
agentrun status --repo /path/to/target --json
```

A minimal code job in `job.json` looks like this.

```json
{
  "id": "A1",
  "title": "Handle empty input",
  "type": "code",
  "goal": "Return an empty result for an empty input",
  "milestone": "Parser",
  "scope": "Parser and existing unit tests",
  "may_touch": ["src/parser.py", "tests/test_parser.py"],
  "leave_alone": ["CHANGELOG.md"],
  "docs": ["README.md"],
  "acceptance": ["Parser tests pass"]
}
```

## Claim a job

You can brief and claim a planned job before choosing a route. The brief marks the worker
as chosen at dispatch, and dispatch records the selected route and regenerates the brief.

Claim uses the target Git repository's `origin/main`. Code jobs require a GitHub.com origin,
configured Git commit identity, and authenticated `git` and `gh` with branch and PR access.
Claim reserves the job's scope across the repository and creates a sibling worktree named
`agentrun-<JOB>-<key>`. A new code claim opens a draft PR from `agentrun/<JOB>`.
A report-only claim creates a detached worktree without a push or PR. The dispatch permission
profile will enforce its read-only policy. Existing claims continue to use their recorded
branch and worktree.

If a claim is interrupted, run the same `claim` command to reconcile its worktree, branch,
and draft PR. The runner preserves unexpected work and reports the obstruction. On a completed
claim, `status --json` includes the worktree, base commit, claim head, and PR reference.

## Receive Claude subscription quota

Claude Code can pass its documented status-line JSON to a local command. Agent Runner
stores the reported five-hour and seven-day windows by local account alias, shared across
projects under the same operating-system user. The status-line receiver reads stdin and
makes no network call. [Claude Code status line reference](https://code.claude.com/docs/en/statusline#rate-limit-usage)

For a new manager session, attach the receiver with a session-scoped settings override.

```sh
claude --settings "$(agentrun quota --account manager --claude-settings)"
agentrun quota --account manager --json
```

Add your usual Remote Control options to the Claude invocation. Use the same alias for
sessions using the same subscription. Use a different alias for a different account. The
receiver is silent. If you already have a custom status line you want to keep, have its script
send the same stdin JSON to `agentrun quota --account manager --capture-claude-statusline`
and return its usual display. Ensure `agentrun` is on the Claude process's PATH.

Claude provides these fields after the session's first API response for supported
subscription plans. A live Claude Code 2.1.336 session delivered both subscription windows
to this receiver. Missing windows show as unknown. A frame that records a new window,
a later reset, or higher usage also confirms any other reported window whose usage and
reset time match the stored values. A frame without any such advance leaves freshness
unchanged, so replayed callbacks alone cannot keep a reading fresh. Lower weekly usage, as
after an early reset, is taken from a worker's stream, or from a frame whose five-hour window
is newer than the stored one. A frame whose five-hour window is older cannot change the weekly
reading. Lower five-hour usage within the same window is ignored. Age is measured from when the stored reading first
appeared or was last confirmed, whichever is later. Readings show as stale after 30 minutes
by default and as expired when their reset time passes. Adjust the display freshness
threshold with `--max-age SECONDS`. Use Claude Code's
interactive `/usage` for a direct subscription view when no recent callback has arrived.

Run `agentrun quota` to see cached readings for the worker accounts in the project's
`.agentrun/config.json`. With configured workers, `--json` returns an array of account
reports. An explicit `--provider` or `--account` selects a single report.

The receiver keeps only quota window values, reset times, the local account alias, and the
timestamps when a sample was first seen and last confirmed. Its database is under
`${XDG_STATE_HOME:-$HOME/.local/state}/agentrun`. It never reads Claude credentials or
transcripts. This increment displays quota. Admission and manager reserve enforcement belong
to the dispatch implementation.

## Read Codex and Antigravity quota

`agentrun quota --provider codex --refresh --json` reads the active ChatGPT account
through Codex's stdio app-server. `agentrun quota --provider agy --refresh --json`
uses `agy usage --json`. Omit `--refresh` to read the cached snapshot. These operations
read provider-reported windows and do not start model turns.
Admission checks the relevant Antigravity Gemini or third-party quota pool for recognized
model IDs. It checks all active pools for aliases that do not identify a quota family.

Run the current integration tests with `python3 -m unittest discover -s tests -v`.

## Configure dispatch and verification

Edit the target project's `.agentrun/config.json`; the runner keeps it out of Git. The worker
entries document that you have selected subscription login and disabled paid overages for that
account. Use the same account alias across projects that share a subscription. The CLI verifies
the current login mode for Codex and Claude. Antigravity's CLI does not expose that as a separate
field, so confirm the account in Antigravity settings.

```json
{
  "project_concurrency": 2,
  "workers": {
    "defaults": {"network": true, "deny_commands": ["git push", "gh pr merge"]},
    "claude": {
      "account": "manager",
      "subscription_only": true,
      "allowed_tools": ["Bash(git status*)", "Bash(git diff*)", "Bash(git add*)", "Bash(git commit*)"]
    },
    "codex": {"account": "codex", "subscription_only": true},
    "agy": {"account": "agy", "subscription_only": true}
  },
  "verification": {
    "profiles": {"standard": [{"id": "unit", "argv": ["python3", "-m", "unittest", "discover"]}]},
    "mandatory": [],
    "generated": ["build"],
    "known_flaky": [],
    "flake_repeats": 2
  },
  "workspace": {"title": "Project status", "public_jobs": {"A1": {"title": "Handle empty input"}}}
}
```

`workers.defaults` holds settings shared by every provider; a provider's own keys override it.
`deny_commands` (default `git push` and `gh pr merge`) lists command prefixes no worker may
run: Antigravity gets `command(PREFIX*)` deny rules and Claude gets `Bash(PREFIX*)` deny rules
in every mode. Codex has no per-command rules; its sandbox and the absence of push credentials
in the reduced worker environment are what stop it pushing. Only `agentrun ready` pushes.

Put global and account concurrency, quota soft and hard thresholds, the Claude manager reserve,
and an optional per-attempt percentage reservation in
`${XDG_STATE_HOME:-$HOME/.local/state}/agentrun/policy.json`. The defaults are four global
workers, two workers per account, 85% soft usage, 95% hard usage, 15% Claude reserve, and zero
estimated reservation. Set `global_concurrency`, `account_concurrency`,
`soft_used_percentage`, `hard_used_percentage`, `claude_manager_reserve_percentage`,
`reservation_percentage`, and `quota_max_age_seconds` there as needed. Claude's status-line
capture supplies its cached windows. Codex and Antigravity refresh before dispatch by default.
To dispatch immediately on an unknown or soft-limited reading, supply `--override-quota "reason"`.
An explicit manual override applies only to the placeholder if no eligible replacement can run.
Known hard limits and concurrency rules still apply.

Claude workers also report quota through their stream. While a Claude attempt runs, the
supervisor reads the `rate_limit_event` lines in its `stdout.jsonl` and stores both subscription
windows (utilization converted to a percentage, plus the reset time) under the worker's account
alias with the same validation and freshness rules as the status line, so readings stay live
while Claude workers run. Malformed or out-of-range values are ignored, nothing else from the
stream is kept, and a capture failure never fails the attempt.

If a Claude dispatch would be refused only because its reading is unknown or stale, it is admitted
provisionally without `--override-quota`. Fresh readings over the soft or hard limit or the manager
reserve are still refused. The attempt's first `rate_limit_event` within 120 seconds of start gives
a live reading. If projected usage meets the hard threshold or manager reserve ceiling, meets the
soft threshold, or the event status is not `allowed`, the supervisor stops the attempt as
`agentrun cancel` would and records a quota refusal naming the window and percentage. A refused
provisional attempt does not count against `attempt_limit`. After `agentrun collect`, the job
is dispatchable again. If no event arrives within 120 seconds, the attempt continues.
Optional per-worker `commit_trailer` and `pr_footer` settings provide attribution. An explicit
empty Claude `commit_trailer` suppresses its default commit trailer when a profile requires an
exact Git command.

Antigravity workers can move a long command into the background, end their turn, and exit
without a reply. Antigravity code briefs therefore tell the worker to run commands in the
foreground, commit, and reply. If a code attempt's JSON stream has no structured reply, or ends
with an unfinished command, the runner resumes the same conversation (`--conversation`) once.
The resume belongs to the same attempt: it keeps the original deadline and consumes neither
`attempt_limit` nor `escalation_limit`. Provider errors are not resumed. If there is still no
reply, status, inspect, and the workspace show `agy exited without reply`, with
`; backgrounded command` appended when the stream shows one. To check work the worker did commit,
collect the attempt and run `agentrun verify JOB --override-worker-status "reason"`. This is
refused without committed changes, and all Git, scope, and test checks still apply. The runner
sets no option that disables background commands, because none has been confirmed for the
Antigravity CLI. Background detection relies on step states and wording in the stream, which
Antigravity does not document.

Antigravity code jobs run with `--dangerously-skip-permissions` and `--sandbox`. This lets the
headless worker edit, run its own checks, and use Git without waiting for interactive approval.
The flag approves every tool permission, so `workers.agy.allowed_tools` does not restrict code
jobs. Use this only for trusted tasks in disposable worktrees. The terminal sandbox remains
enabled, but it is not a boundary for every Antigravity tool. Antigravity report jobs keep their
separate read-only permissions. Collection still classifies permission failures from providers
that enforce them and records denied commands from local event logs when available.
[Antigravity headless permissions](https://antigravity.google/docs/cli/headless/#permissions-in-headless-mode)
· [Antigravity CLI permission rules](https://antigravity.google/docs/permissions/?tab=cli)

Test commands are trusted repository-owner input. Configure each as an argument array and use
a separate `rerun_argv` when you have a command that isolates the failure. Reruns that all pass
are classified as a known flake only for configured command IDs. A matching failing command
on main is reported as `baseline_also_failed` and still blocks readiness because the runner
cannot infer that the same individual tests failed. Test output runs in disposable worktrees.
Set `verification.allow_empty` explicitly for code projects whose verification is limited
to the mandatory Git checks.

```sh
agentrun dispatch A1
agentrun wait A1
agentrun collect A1
agentrun verify A1
agentrun ready A1
# After the human merges A1 in GitHub
agentrun merged A1
```

The supervisor collects an attempt as soon as its worker exits, so `status`, `workers` and the
workspace view show `returned` or `failed` rather than `running`. `agentrun collect A1` then returns
that stored result.

Prefer `agentrun dispatch A1 --when-quota-allows` over `--override-quota` when quota is the
only blocker. It dispatches immediately if admitted. Otherwise, if a blocking quota window has
a future reset, the job is queued until the earliest such reset plus `quota_reset_margin_seconds`
from the shared policy (default 120 seconds). Without a known future reset, dispatch reports the
admission error.

Use `agentrun dispatch A1 --not-before 90m` to schedule a fixed start. The flag accepts durations
such as `90m` or `5h` and ISO-8601 date and time values such as `2026-12-10T15:00:00Z`. Times
without an offset use UTC, and dates alone start at midnight UTC. The start must be in the future
and at most 31 days away. Combine the
flags to wait until the fixed time and then reschedule for a quota reset if needed. Scheduled
dispatches always run admission without an override.

The detached waiter survives the manager session and refreshes Codex or Antigravity quota before
admission. For Claude, if the latest stored reading for a window has reached its reset, the
waiter uses 0% for that window for admission only and records the assumption. Newer readings
take precedence, and a window with no reading stays unknown. The quota display keeps showing
expired readings as expired. Other admission or launch errors end the schedule.

`agentrun status`, `agentrun inspect A1`, and the workspace show the start time and reason.
`agentrun cancel A1` removes the schedule and returns the job to claimed so you can dispatch
or schedule it again. If the waiter dies, `agentrun recover` restarts it or reports the restart
error. A failed schedule leaves the claim
available, with the failure reason in `agentrun inspect A1`.

After GitHub confirms the merge, `agentrun merged JOB` safely removes the runner-owned
worktree, including ignored and configured generated files, and the local and origin
branches at their recorded heads. It reports preserved items with reasons and retries
only unfinished cleanup when run again.

### What `verify` checks

`agentrun verify` blocks only on what protects the project and the main branch:

- the configured suites pass on the job's head (a suite that fails once and then passes its
  reruns counts as a pass, reported as `flake` so the test can be fixed);
- the worktree has no uncommitted tracked changes and no untracked, unignored files outside
  `verification.generated` (git-ignored files such as caches are not counted);
- the job's original base is still in its history, the branch merges cleanly with `origin/main`,
  and no changed path matches `leave_alone` or runner metadata (`.git`, `.agentrun`);
- the job's head and `origin/main` did not move while the suites ran.

`may_touch` is advisory: it shapes the brief and the claim, and paths outside it are reported as
`scope_notes` without failing verification. Merge checks against other open job branches and
merge commits in the job's history are reported for information only (the merge queue rebases
with `--no-rebase-merges`). Running `verify` again on an unchanged head, main and policy reuses
the passing report instead of rerunning the suites. Protected paths in `merge.protected_paths`
still keep a job for the human to merge.

If a saved reply failed collection and a parser change addresses the failure, use
`agentrun collect A1 --reparse` to process the same output and retain the earlier result.

A report-only worker writes `report.md` into the per-attempt artifact directory and
receives the detached source snapshot as an input path. Review the artifact locally,
then call `agentrun accept JOB`. Acceptance records its path, digest, and attempt ID.

Use `agentrun dashboard --watch` in a separate tmux pane next to the interactive manager.
Reattach with `tmux attach` after SSH reconnects. Running attempts have their own detached
supervisors. `agentrun recover` marks a dead supervisor's attempt interrupted, and terminates
a still-identifiable owned worker group. It does not relaunch the job. Logs and metrics remain
under `.agentrun/logs/` and `.agentrun/metrics/`.

### Automatic merge queue

Projects use human merges by default (`merge.mode: "manual"`). To enable the merge queue,
add a `merge` object to the project's `.agentrun/config.json`.

```json
{
  "merge": {
    "mode": "auto",
    "method": "merge",
    "protected_paths": [".github/workflows/**"],
    "require_clean_main": true
  }
}
```

With auto mode, `agentrun ready JOB` queues eligible code jobs and starts a detached
runner. The runner takes one job at a time, rebases it onto the latest `origin/main`,
checks scope, and runs the job's full configured verification profile, including mandatory
checks. It publishes the verified job head with a force-with-lease push and confirms the
head in GitHub. If main advanced, it rebases and verifies again. It requests an immediate,
head-matched GitHub merge using `merge.method` (`merge` by default, `squash`, or `rebase`)
and runs the existing merged cleanup. GitHub still enforces repository protections.
Rebases and tests use temporary worktrees. The queue keeps the manager checkout untouched
for either value of `merge.require_clean_main`, which defaults to `true`.

Jobs that touch a repository-relative glob in `merge.protected_paths`, or set
`"merge": "manual"` in the job spec, stay ready for the human. A conflict, verification
failure, draft, or requested changes leaves the job in `needs-attention` with a reason.
After addressing the reason, run `agentrun verify JOB` and `agentrun ready JOB` again.
Managers still never merge by hand. For a human merge in an auto project, pause the queue
and wait for its current job to finish before merging. Resume the queue afterward.

```sh
agentrun merge-queue status
agentrun merge-queue pause
agentrun merge-queue remove JOB
agentrun merge-queue resume
agentrun merge-queue run
```

Pause prevents the runner from starting another job. Remove takes a waiting job out of the
queue and leaves it ready. Resume starts a detached runner, and run drains the queue in the
foreground. Use `agentrun recover` after an interruption to reconcile the in-flight job
and restart pending work. The workspace shows queue status and recent decisions, which
are recorded in `.agentrun/metrics/events.jsonl`.

### Auto-dispatch dependents

Projects keep dependent dispatch manual by default (`auto_dispatch.mode: "off"`). To enable
automatic dependent dispatch, add an `auto_dispatch` object to `.agentrun/config.json`:

```json
{
  "auto_dispatch": {
    "mode": "on"
  }
}
```

When enabled, every transition to `merged` (via `agentrun merged` or the automatic merge queue)
or `accepted` (via `agentrun accept`) finds `planned` or `briefed` dependents whose dependencies
are now all satisfied. For each eligible dependent, Agent Runner briefs, claims, and dispatches
it automatically through runtime route confirmation (never with `--override-quota`). Managers
still route jobs up front with `agentrun route` when they want a planning placeholder or pinned
route; dependents without a placeholder select a suitable ladder's starting tier.

Set `"auto_dispatch": false` in a job spec to opt a specific job out. Jobs refused by the brief
checks (such as code jobs with `design_pass: true` missing `design_answers`) or for which runtime
confirmation finds no runnable route are left undispatched with the reason recorded in
`.agentrun/metrics/events.jsonl` and shown in `agentrun status` and the workspace view. A
quota-only refusal queues the dependent via `--when-quota-allows` when a future reset is known;
a concurrency refusal marks it waiting and retries automatically when a running attempt finishes.

## Workspace

`agentrun workspace build` writes a self-contained HTML snapshot. Enable approved project
titles, summaries, and designs in the workspace configuration before publishing. The HTML
uses stable element IDs and excludes raw worker output, prompts, local paths, and source files.
`agentrun workspace publish` reports the file, previous artifact version, and content hash.
The manager publishes privately using Claude's Artifact tools and records the result with
`--record-slug`, `--record-version`, `--record-hash`, and `--private-confirmed`.
`agentrun workspace serve` provides a read-only loopback view at port 8765 by default. To view
it from a workstation, forward the port over authenticated SSH, for example
`ssh -L 8765:127.0.0.1:8765 user@host`. Artifact annotations and ingestion are Phase 2.

While the server runs, it refreshes quota in the background for the configured Codex and
Antigravity worker accounts. Set `workspace.quota_refresh_seconds` in `.agentrun/config.json`
to change the interval. The default is 60 seconds, the minimum enabled interval is 30 seconds,
and 0 disables automatic refresh. Refreshing starts no model turns. If a refresh fails, the last
successful reading remains cached. Claude quota continues to arrive through its status line.

The served view also has a read-only page for every job at `/jobs/<ID>`, reached from the
"Open job page" link at the top of each job's dropdown. It shows everything `agentrun inspect`
shows, laid out for reading: title, state, milestone, goal, scope, acceptance checks, docs,
`may_touch` and `leave_alone`, dependencies and dependants (linked to their pages), scores,
limits, the route with its reason and history, the claim, each attempt (start, end, elapsed time,
token usage, worker status, and the last 200 lines of the worker reply in a collapsed block),
verification results, the pull request and merge state, and the latest brief in a collapsed block.
`/jobs/<ID>.json` returns the same JSON as `agentrun inspect <ID> --json`. Pages are rendered on
each request with `Cache-Control: no-store`, use the same Host allow-list and loopback binding as
the overview, escape all spec text, briefs and worker replies, and return 404 for unknown or
malformed IDs and for any other path. Job pages exist only in the served view: `agentrun workspace
build` and `publish` keep writing the overview snapshot alone, without job-page links, because job
pages contain private spec text and worker output.

The overview keeps quota in one collapsed section at the top. Its summary shows, for each provider,
the name in the provider colour with compact 5-hour and weekly bars, the percentage used and the
status (ok, soft, hard or unknown), on one line on wide screens. Opening it shows the full quota
panels. Jobs are grouped under headings with counts, each group in natural ID order (N2 before
N10): **Needs you** (returned or running without an active attempt, verified, ready to merge,
failed, blocked, verification failed, or a Claude handoff awaiting confirmation), **Working**
(claimed, queued or running attempts), **Up next** (planned, briefed or routed, not yet claimed),
and **Done** (merged or accepted, most recently completed first) as a collapsed section. Empty
groups are omitted, except that "Needs you" says so when nothing needs attention. The per-job
token comparison lives on its own page, `/tokens`, linked from the "Token usage" link beside the
Jobs heading. It is rendered live on each request with the same Host allow-list, `no-store` cache
header and escaping as job pages. The static snapshot from `agentrun workspace build` has no
`/tokens` page and omits the link; job cards keep their own token totals.

## Verification and operating limits

Run `python3 -m unittest discover -s tests -v` for the default suite. Provider and GitHub test
fixtures use local processes and a test Git origin. The live Phase 0 smoke tests and live Claude
quota check are recorded in [PHASE_0_CAPABILITIES.md](PHASE_0_CAPABILITIES.md).
After approving one subscription turn with overages disabled, run an opt-in report-permission
probe with `AGENTRUN_LIVE_APPROVED=1 AGENTRUN_LIVE_PROVIDER=claude python3 -m unittest discover -s tests -p test_live.py -v`.
Supported provider names are `claude`, `agy`, and `codex`.

- The supervisor currently targets Linux and uses PID start time plus boot identity for signals.
  Provider descendants that deliberately leave the supervised process group are outside the
  cancellation guarantee.
- Worktrees are not security sandboxes. Worker CLI profiles and a reduced environment limit
  permissions. Use a dedicated OS user or VM when the repositories or workers are untrusted.
  Claude passed a live linked-worktree test with explicit Edit, Git add, and Git commit rules.
  Antigravity passed a live linked-worktree code pilot in full-auto permission mode with the
  terminal sandbox enabled. Full-auto approves every tool permission, so use it only for trusted
  work in disposable worktrees.
- Dispatch checks Codex sandbox startup before launching a worker. For Codex code jobs with
  `workers.codex.allow_git_metadata: true`, Agent Runner resolves both the linked worktree's Git
  directory (`--git-dir`) and shared Git directory (`--git-common-dir`) and passes a named Codex
  permissions profile extending `:workspace` via `-c` overrides on dispatch and resume, granting
  write access to both paths inside the sandbox while keeping `--ignore-user-config`. Codex report
  jobs, code jobs without `allow_git_metadata`, and interviews keep the default `workspace-write`
  sandbox with no Git directory grants. Verify linked-worktree commits in the real Codex sandbox
  without starting a model turn with
  `AGENTRUN_LIVE_CODEX_SANDBOX=1 python3 -B -m unittest discover -s tests -p test_codex_sandbox.py -v`.
- The Codex adapter accepts the boolean `workers.codex.network` setting in
  `.agentrun/config.json`. It defaults to `false`. Once dispatch forwards this setting,
  `true` enables sandbox network access for code jobs that need local test servers and
  headless browsers, with either Codex sandbox configuration. This grants outbound network
  access as well as loopback access. Report jobs retain their default network restrictions.
  Always run browser tests with fresh, temporary profiles. Workers must never browse with
  signed-in profiles. The opt-in command above also checks loopback sockets and, if installed,
  Playwright Chromium from `~/.cache/ms-playwright` in both network-enabled sandboxes.
- A live private GitHub scratch pilot confirmed empty-commit draft creation, PR readiness,
  human merge observation, and worktree cleanup. Private Artifact publication still requires
  confirmation in the manager session.

## Phase 2 workflows

### Continue work or check an integration

Set `attempt_limit` in the job specification before claiming it (default 4). Each dispatch,
follow-up, retry, and external handoff counts toward that limit, except an attempt stopped by
the machine or provider: killed (exit 137 or SIGKILL, for example out of memory), interrupted,
failed to launch, or rate limited. Collection reports those as `resource_stop`.

When a code attempt stops without success and leaves uncommitted work, collection commits it in
the job's worktree (`salvaged_commit`, message "JOB: salvage uncommitted work ...") so a retry,
on the same provider or another, starts from it. A claimed job's route can change between
attempts: run `agentrun route JOB ...` while no attempt is active, then `agentrun retry JOB`
(a follow-up cannot cross providers because it reuses the worker's session).

`agentrun plan edit` also amends a claimed job between attempts (state `claimed`, `returned` or
`failed`): goal, acceptance, docs, limits and scope can change, the claim and branch stay, and a
fresh brief is saved for the next attempt. New `may_touch` paths are reserved first and refused
if they overlap another active claim. `type` and `depends_on` cannot be amended.

`agentrun route` refuses model and effort pairs a provider rejects, such as an Antigravity
`gemini-4-neon-medium` model at effort `low`. Collect an attempt before continuing.

```sh
agentrun followup A1 'Add the missing edge-case coverage'
agentrun retry A1 --reason 'Start a fresh provider session'
agentrun trial-merge A1 B2 --profile fast
```

A follow-up reuses the exact session ID. A retry keeps the existing claim and starts a fresh
provider session, preserving committed work and prior attempt artifacts. Local changes block a new
attempt until the manager addresses them. A trial merge evaluates both collected heads against a
fresh main, then runs the selected suite on temporary commits. It leaves the job branches and
readiness state alone. Verification profiles can be arrays of commands or objects such as
`{"inherits":["fast"],"commands":[{"id":"integration","argv":["python3","-m","unittest","discover","-s","tests"]}]}`.
Mandatory checks apply to inherited profiles and trial merges.

### Hand work to an existing Claude session

Add `"handoffs": ["interactive"]` to the approved Claude worker profile. Include `"cloud"`
only for jobs with a cloud session restricted to the reserved branch. `agentrun handoff start
A1 --kind interactive --session SESSION` prepares a brief file. The manager shares it with the
selected session and brings back a JSON receipt with `session_id`, `reply`, and optional
`model` and `usage`. A cloud receipt also provides `head`, the exact commit published to the
reserved remote branch. Agent Runner checks the commit, branch, and scope before fast-forwarding
its local claim. The ordinary verification and readiness checks still apply.

Use `agentrun handoff finish A1 --result receipt.json` and then `agentrun collect A1`.
For external work that was stopped in Claude, use `handoff finish A1 --stopped-confirmed`.
An external attempt holds an admission slot until the manager records its result or confirms
that it stopped. Timeouts and cancellation requests are displayed for manager action.

### Run and review a model interview

Use `agentrun interview models --provider codex` or `--provider agy` to discover installed
provider model choices. Claude's account-specific model list is available in its interactive
`/model` picker.

Provide a manifest with the suite name, exact provider/model/effort choices, and tasks. Each
task specifies an ID, complexity level 1–5, fixture directory relative to the manifest, prompt,
and kind `code` or `review`. Keep held-out tests with the independent grader. The runner
copies and fingerprints regular fixture files, and runs attempts sequentially in fresh working
directories. Configure `repeats`, `runtime_seconds`, `max_turns`, and `max_wall_seconds`
in the manifest. The approved run shares operational admission limits.

```sh
agentrun interview run suite.json
agentrun interview run suite.json --approved --model MODEL
agentrun interview results RUN_ID
agentrun interview grade RUN_ID grades.json
agentrun interview compare RUN_ID
agentrun interview publish RUN_ID --version reviewed-v1
```

The first command previews the run. Use `--all` to run the full manifest or `--new-models`
to select provider/model/effort combinations absent from published profiles. Supplying
`--approved` starts subscription turns. The grader's JSON is
`{"grades":{"ATTEMPT_ID":{"score":0.8,"mandatory_pass":true}}}`. Aggregate results retain
sample sizes, resolved model IDs where reported, provider-specific token breakdowns, and
unknowns. The published version is immutable. The repository supplies the interview fixtures
and grading evidence.

### Tests in CI

When the repository's own CI runs the tests on every pull request, set
`"verification": {"tests_in_ci": "verify", ...}` (the check's name). `agentrun verify` then runs
only the checks it needs to manage the job (clean tree, scope, base preserved, clean merge with
`main`, stable refs, worker status) and records that the tests are the `verify` check. The human
merges once that check is green. `agentrun ready` marks the PR ready, then waits
(`verification.ci_timeout_seconds`, default 3600) for that check on the exact head; a failed,
cancelled or missing check turns the PR back to draft and returns the job. `--no-wait-ci` skips the
wait. Where the plan allows it, also make the check required so GitHub enforces it.

### Agree the ladders, approval gates and quota order

Agree the model ladders with the human when a project starts, and change them only when the
human asks. The commands write `routing` in `.agentrun/config.json`:

```sh
agentrun routing ladder claude opus/low opus/medium opus/high   # lowest tier first
agentrun routing approval --efforts high --models astra          # tiers that need approval
agentrun routing quota-order on                                  # the default
agentrun routing show
```

A route on a gated tier needs `agentrun route JOB ... --approved "who approved and why"`, and
the approval is kept in the route's reason. Automatic choices at dispatch never move a job onto
a gated tier. With quota order on, dispatch moves an unpinned job to an equivalent tier on
another provider when that provider's unused quota (below the soft threshold) resets sooner, so
quota that is about to expire is used first. `--pin` keeps the planned route.

### Escalate to a higher model tier

Configure optional `routing.ladders` in `.agentrun/config.json` to map each provider to an ordered
list of tiers, lowest first:

```json
{
  "routing": {
    "ladders": {
      "agy": [
        {"model": "gemini-4-neon-low", "effort": "low"},
        {"model": "gemini-4-neon-medium", "effort": "medium"},
        {"model": "gemini-4-neon-high", "effort": "high"}
      ],
      "codex": [
        {"model": "gpt-6.2-sol", "effort": "low"},
        {"model": "gpt-6.2-sol", "effort": "medium"},
        {"model": "gpt-6.2-sol", "effort": "high"}
      ]
    }
  }
}
```

When a ladder is configured for a candidate's provider, `agentrun route A1` previews the ladder's
lowest tier as the suggested starting tier and the next tier for escalation. After collecting a
failed or unsatisfactory attempt, escalate explicitly to the next higher tier (or pick a specific
higher tier on the same ladder with `--model` and `--effort`):

```sh
agentrun escalate A1 --reason 'Low tier failed the edge-case tests'
agentrun escalate A1 --model gemini-4-neon-high --effort high --reason 'Jump to top tier'
```

Escalation updates the job's route with `source: "escalation"`, records the route history shown by
`agentrun routing report`, writes a new brief version naming the new tier, and starts a fresh
provider session on the existing claim and worktree while preserving committed work. Escalation
attempts count against the job spec's `escalation_limit` (`null` defaults to `1`; `0` forbids
escalation) rather than `attempt_limit`, and still go through normal admission, quota, and
concurrency checks.

### Recommend a route and review policy

In project configuration, set `routing.profile` to a reviewed version and provide
`routing.candidates`. Each candidate names a provider, model, and effort. Optional fields
include `tools`, `max_complexity`, and an ordinal `cost_rank` from 1 (lower cost) to 10.
`agentrun route A1` previews a recommendation, available alternatives, and the budget evidence.
Use the explicit route flags to record a planning placeholder. Add `--pin` to keep that route
fixed at dispatch. A job spec can also set `"route_pinned": true` to pin its selected route.

At dispatch, including scheduled dispatch, Agent Runner checks current quota and the Claude
manager reserve, concurrency, worker capabilities, earlier attempts, and reviewed evidence for
the job's complexity. It keeps an eligible placeholder unless the evidence supports a cheaper
tier on another configured ladder. If the placeholder cannot run, it looks for an eligible
equivalent tier on another ladder. Ladder positions define equivalent tiers. Without a
placeholder, dispatch considers only the starting tier of each configured ladder. A placeholder
outside its configured ladder can still be used, but has no equivalent tier for automatic
substitution. Only explicit escalation can move a job to a higher tier.

Declare required tools in the job spec and list supported tools in the routing candidate or
worker profile. Acceptance checks and verification commands that identify browser or socket
use require a worker with those capabilities. Set `"requires_network": true` on a verification
command when its name and arguments do not reveal that requirement. Codex code jobs need
`workers.codex.network: true` for these checks.

Confirmation checks quota without an override. A pinned route that cannot run follows the
normal refusal or scheduling path. Agent Runner refreshes the brief when it changes the route.
`agentrun inspect`, `agentrun status`, and the workspace job page show the placeholder,
confirmed route, and confirmation reason. Route history and the dispatch event also include
the inputs used for the decision.

`agentrun routing report` lists
recorded selections and the active profile. To roll back, select a previous published version.
`agentrun retro --proposal proposed-settings.json` shows lessons, operational event counts,
and a unified policy diff for review.

### Import feedback and use the terminal dashboard

Record each private artifact publication with its slug, version, and hash. Export comments in
the following format using the anchor from the published page.

```json
{"artifact_slug":"project","artifact_version":"v1","comments":[
  {"thread_id":"thread1","comment_id":"comment1","anchor":"job-A1","body":"Check this assumption"}
]}
```

Use `agentrun feedback import export.json`, `agentrun feedback list --json`, and
`agentrun feedback resolve COMMENT_ID --note 'Addressed in the brief'`. Imports deduplicate
comments and validate their recorded anchors. The public snapshot displays an open-comment count.
The manager handles any external replies.

Install the optional dashboard with `python3 -m pip install -e '.[tui]'` and run
`agentrun dashboard --interactive`. The standard `dashboard --watch` works with the core
dependencies. `agentrun tmux --name my-project` opens a detached shell and dashboard.

Phase 2 local validation uses fake providers and disposable Git repositories. Claude and
Antigravity report-only permissions also passed approved live pilots. Real Claude interactive and
cloud handoffs and artifact comment export require further live checks.
