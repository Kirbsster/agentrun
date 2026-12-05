# Brief for Codex: build `agentrun`, a deterministic runner a manager Claude session uses to task Claude, Codex and Gemini

## Goal

Build a Python package and CLI, `agentrun`. A **manager Claude session** uses it to plan a large
software goal, split it into clean jobs, hand each job to the best-suited worker (Claude
subagent, Codex CLI or Gemini `agy` CLI), track the jobs and verify the results. The human talks
only to the manager. Everything that can be deterministic lives in `agentrun`, so the manager
spends its tokens on judgement: design, review and decisions.

The aim is to get the most out of the human's **total quota across the three platforms**:
- few, well-specified jobs;
- no piecemeal back-and-forth;
- each job matched to the model and effort level that suit it;
- token cost of every call measured and recorded.

Expect iteration. Build a working minimum first (phase 1 below). Keep every policy (routing,
effort levels, flaky tests, reply contract) in config, not in code.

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
   outside the job, but DO update every caller".
3. **Design pass, then build.** For jobs with open design questions:
   - the worker first writes a short design doc (questions, options, recommendation) and no code;
   - the manager puts only the genuinely open questions to the human;
   - the build brief then carries the human's answers verbatim.

   This cost one cheap pass and saved a wrong build.
4. **One job, one branch, one PR, based on main. Never stack.**
   - A job claims its work with an empty commit and a draft PR titled `<JOB-ID>: …`.
   - The human merges, one PR at a time. The runner must never merge and never push to main.
5. **The worker's reply is a contract.**
   - The final reply is at most 4 lines: `COMMITS|PR`, `STATUS`, `TESTS` (counts per suite) and
     `UNSURE`.
   - Longer detail goes in files (PR body, design doc, a JSON report).
   - The runner parses and validates the reply and stores it. The manager reads the parsed
     summary, not raw logs.
6. **The manager verifies; it doesn't trust.** After every worker finishes, the runner:
   - checks the worktree is clean and the commits are on the right branch;
   - runs `git merge-tree` against `origin/main` and against every other open job branch, to
     predict conflicts before the human merges;
   - runs the test suites (each repo configures its commands: a fast suite, a browser suite and
     JS tests, each run with chosen environment variables);
   - reruns failures alone. A failure that passes N/N alone, and is on the repo's known-flaky
     list, is reported as a flake, not a failure. A failure off the list is a real failure, even
     if it passes on rerun.
   - optionally builds a throwaway trial merge of two open branches and runs the fast suite on
     it.
7. **Worktrees are the unit of isolation.**
   - Create them as `<agent>/<job>` branches from fresh `origin/main` in a sibling folder.
   - Remove them only after the PR merges.
   - Never stash, reset, clean or force-push anything the runner didn't create.
   - A worker that lands second rebases its own branch.
8. **The platforms differ in ways that matter.**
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
     agy -p "<brief>" --model <id> --dangerously-skip-permissions \
       --print-timeout 4h
     ```
     - The model ID carries the effort level (`gemini-4-neon-high`, `gemini-4-neon-medium`);
       `--effort` conflicts with an ID that includes one, so route effort by choosing the ID.
     - A follow-up uses `agy -c -p "<message>"`.
     - Gemini has network access: it pushes and opens or updates PRs itself.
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

     A separate session keeps the manager's context small. Use it for Claude-fit jobs that need
     no conversation with the manager: design passes, cross-cutting changes with a settled
     design, reviews of another worker's PR. Subagents are for quick lookups only.
   - The host may deny launching another agent or deleting a worktree until the human allows it.
     The runner must surface a denied action as a clear "needs human: run `<command>`" item, never
     retry it silently or work around it.
9. **Run in the background; never poll.**
   - Worker runs are long (10 minutes to 2 hours). The runner launches them detached, records the
     PID and log paths, and exits.
   - `agentrun wait` or a completion hook wakes the manager. Status queries are cheap and read
     state files only.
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

## Routing: put each job on the right model

Make routing a scored, configurable policy, and **learn from outcomes**:
- record, per job: model, effort, token and quota cost, wall time, follow-ups needed, test
  results on first return, and conflicts;
- `agentrun routing report` summarises cost and first-pass success rate by platform and job type.

Start from these job types and default fits. They are from experience; the data should be allowed
to overturn them.

| Job type | Example | Default fit |
| --- | --- | --- |
| Architecture or design decision, cross-cutting model change, final review | moving an entity between documents, changing schemas | Claude (the manager, or a separate Claude session) |
| Independent review of another platform's PR | second opinion before the human merges | a separate Claude session, or the platform that didn't write it |
| Large mechanical refactor with a precise spec | registering domain kinds through a registry; moving a feature to another owner across about 60 files | Codex (high-capability model) |
| Bounded feature or API cleanup with tests | typed handles, extra argument forms, clearer errors | Gemini (high) or Codex |
| Design-only analysis (read code, write questions and recommendations) | "how does X work today, what must be decided" | Codex or Gemini at medium effort, cheap and read-only |
| Flaky-test or browser investigation | intermittent UI test | any; low priority |
| Docs, README and examples sweep | | cheaper model or effort |

Routing inputs:
- job type and estimated size (files touched, from a quick `rg` survey);
- which platform has quota left;
- whether the job needs network (to push or open PRs);
- the parallel jobs already running, to avoid file overlap.

## Performance metrics and lessons learned

The runner records how well the approach works, so the human and the manager can change it with
evidence. Record everything as append-only JSON lines in `.agentrun/metrics/`. One record per
event (dispatch, return, follow-up, verify, PR ready, merge), each with job ID, platform, model
and effort. Derive the rest from those records:

- **Per job:**
  - tokens in and out, and quota used (measured or estimated, labelled);
  - wall time per phase: queued, running, verifying, waiting for review, waiting for merge;
  - follow-ups needed and why (failed tests, missed scope, wrong design, conflict);
  - first-pass result: tests passing on first return, and whether the brief's acceptance tests
    held;
  - scope adherence: files touched outside `may-touch`, or anything on the `leave-alone` list;
  - review findings the manager raised; rebase or conflict count; size of the diff.
- **Per platform, model and job type:** cost per merged job, first-pass success rate, mean
  follow-ups, mean wall time, and how often the manager had to fix work by hand.
- **Manager overhead:** the manager's own tokens spent on briefing, verifying and reviewing each
  job, so the cost of coordination is visible next to the cost of the work.
- **Human waits:** time each "needs human" item waited, so you can see where the human is the
  bottleneck.

Lessons learned:
- `agentrun lesson add "<text>" --job <id> --tag <brief|routing|verify|platform|process>`
  records a lesson when it happens: a brief that was missing a line, a platform quirk, a flaky
  test.
- `agentrun retro [--milestone <m>]` writes `LESSONS.md` for the project: metrics for the
  period, the lessons recorded, and **proposed changes** to brief templates, routing weights and
  the flaky list. Each proposed change is a diff the human approves; the runner never changes
  its own policy unapproved.
- Keep a cross-project `~/.agentrun/LESSONS.md` that new projects start from. `MANAGER.md`
  tells a fresh manager session to read it first.

## Quota

Each platform's remaining quota should appear in the workspace and feed routing.
- **Investigate what each CLI actually exposes** (rate-limit fields in session logs, usage or
  status commands, response headers). Implement one adapter per platform.
- Where nothing can be read, estimate from recorded token counts against a limit the human
  configures, and **label it as an estimate**.
- Never scrape credentials or call billing APIs without the human's explicit setup.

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

**Primary form: a private claude.ai artifact page**, the same kind of page the human has
already used for design mockups. Those work well on a phone and the human can annotate them:
claude.ai artifacts take pinned comments on any element, which the manager can read and answer
with its artifact tools.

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

The page must not show secrets, credentials or full prompts, only titles and summaries. Artifact
pages start private to the human; the runner never shares them.

## Commands (JSON output with `--json`; terse human output otherwise)

- `agentrun init --repo <path> [--project <name>]`: creates `.agentrun/` with config, state and
  workspace.
- `agentrun plan add|edit|list`: the job graph, stored as YAML or JSON. Each job has:
  - id, title, type, goal and milestone;
  - depends-on;
  - scope, may-touch and leave-alone;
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
- `agentrun claim <job>`: worktree, empty commit, push and a draft PR.
- `agentrun dispatch <job>`: launches the worker detached and records the session ID so it can
  be resumed.
- `agentrun followup <job> "<msg>"`: resumes the same worker session; the manager keeps the
  message short.
- `agentrun collect <job>`: parses the reply contract and records the result and tokens.
- `agentrun verify <job>`: cleanliness, merge-tree against main and other open branches, test
  suites, flaky-rerun policy, an optional trial merge. Writes a verification report.
- `agentrun ready <job>`: pushes if needed, writes the PR body from the reports, marks the PR
  ready. Never merges.
- `agentrun merged <job>`: notices the merge and removes the worktree, or prints the "needs
  human" command if that is denied.
- `agentrun status` and `agentrun wait [--any]`; `agentrun workspace build|publish`;
  `agentrun routing report`.

## Engineering requirements

- **Language and dependencies:** Python 3.11+, standard library first; small, justified
  dependencies only (for example a YAML parser).
- **Isolation:** every subprocess call goes through one module, so tests can fake git, gh, codex,
  agy and claude.
- **Tests:** unit tests for parsing, routing, state transitions, flaky policy and merge-tree
  interpretation. One end-to-end test drives a fake repo with fake worker CLIs.
- **Concurrency:** idempotent commands and file locks on state, so two manager calls can't
  corrupt it.
- **Logs:** logs stay in `.agentrun/logs/`. The manager is only ever shown the parsed summaries
  and log tails, to save tokens.
- **Safety:** nothing destructive on branches or worktrees it didn't create. No secrets in state
  or the workspace.

## Phases

1. **Minimum:**
   - init, plan, brief templates, claim, dispatch for Codex, Gemini and headless Claude
     sessions, collect with the reply contract, verify (merge-tree and test commands with the
     flaky policy), status;
   - the metrics event log from day one (the data can't be recovered later), and `lesson add`;
   - the phone-friendly workspace page with stable element IDs, the artifact publish hand-off,
     and local serving;
   - `MANAGER.md`.
2. **Next:**
   - routing with outcome records and the report; `retro` with proposed policy diffs;
   - quota adapters and estimates;
   - follow-ups and resume; trial merges;
   - Claude hand-offs to interactive and cloud sessions; feedback ingest from artifact
     comments.
3. **Later:** design-pass workflow helpers; milestone burndown; per-job cost charts.

Deliver phase 1 working end to end, with tests and a README. List the phase 2 items you found
harder than expected and the platform facts you could not verify (quota sources especially).
