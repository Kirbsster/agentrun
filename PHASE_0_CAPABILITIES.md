# Phase 0 provider capabilities

Probed on 2026-12-05 on Linux x86-64 for the [revised brief](CODEX_BRIEF_REVISED.md). Installed versions are Codex CLI 0.174.0, Antigravity CLI 1.5.25, Claude Code 2.1.336, Git 2.53.0, GitHub CLI 2.106.0, Python 3.14.4, SQLite 3.46.1, and tmux 3.6. WezTerm was absent from the server PATH. The Agent Runner directory has no Git metadata or remote.

## Capability matrix

| Capability | Codex | Gemini via Antigravity | Claude Code |
| --- | --- | --- | --- |
| Authentication | `codex login status` and the stdio app-server's `account/read` confirmed ChatGPT authentication. The read used `refreshToken: false`. | `agy usage --json` successfully read account quota. Its output did not identify the billing mode. | `claude auth status --json` reported a first-party claude.ai subscription login. |
| Model and effort discovery | App-server `model/list` returned eight exact IDs with per-model effort choices. | `agy models` returned exact IDs and effort-labelled presets, including `gemini-4-neon-low`. Help advertises `--effort` from `low` through `max`, with valid choices depending on the model. | Help advertises `--model` and effort levels `low`, `medium`, `high`, `xhigh`, and `max`. The documented account-specific picker is interactive `/model`. |
| Headless interface | Help advertises `exec --json` for JSONL and `-o` for the final reply. Resume takes a specific session ID. | Help advertises `-p`, JSON and streaming JSON, `--print-timeout`, and explicit `--conversation <id>`. | Help advertises `-p`, JSON and streaming JSON, `--session-id`, and `--resume <id>`. |
| Account quota | App-server `account/rateLimits/read` returned per-pool limits and two populated windows with `resetsAt`, `usedPercent`, and `windowDurationMins`. The response also supplies credit and spend controls. | `agy usage --json` returned `SUCCESS` with zero model turns. It supplies `command.data.groups[].buckets[]` with bucket ID, window, remaining fraction, and reset time when applicable. One disabled bucket omitted reset time. | The first-party documentation describes interactive `/usage` with usage bars, reset information, and a stale-data indicator. The installed help and auth status exposed no comparable standalone machine-readable account snapshot. Until verified, report account headroom as unknown. |
| Permission interfaces | `exec` advertises explicit sandbox and approval controls. A real `codex sandbox linux -- /bin/true` exited 1 with `bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted` on this host. Sandboxed tool execution is blocked here. | Help advertises `--sandbox`, `plan`, and `accept-edits`. Headless authorization for writes, shell commands, and linked-worktree Git commits requires a separate fixture test. | Help advertises `dontAsk`, tool selection, explicit allow and deny lists, and strict MCP configuration. Headless linked-worktree Git commits require a separate fixture test. |
| Resume and interruption | `exec resume` accepts an explicit ID. Installed app-server schemas also expose `thread/resume`, `turn/interrupt`, and thread token usage notifications. | Use the explicit conversation ID. Google documents terminal statuses including canceled, interrupted, and waiting for input. | Use the explicit session ID. Anthropic documents SIGTERM for headless cancellation. |

The installed Codex model IDs were `gpt-6.2-sol`, `gpt-6.2-astra`, `gpt-6.1-terra`, `gpt-6.1-sol`, `gpt-6-astra`, `gpt-6-sol`, `gpt-6-luna`, and `gpt-5.6-luna`. The first six advertised through `ultra` and the Luna entries through `max`. These are observations of the configured account on the probe date. [Codex app-server protocol](https://github.com/openai/codex/blob/main/codex-rs/app-server/README.md)

Google documents calling the unmodified Antigravity CLI in headless mode from another harness. Its headless result describes input, output, thinking, cached-read and total counts, with streaming updates that may contain per-step usage. Store the provider's reported totals and breakdowns and avoid adding step totals to a final total. [Antigravity headless mode](https://antigravity.google/docs/cli/headless/) · [Antigravity FAQ](https://antigravity.google/docs/faq)

Claude Code supports configurable usage credits on subscription accounts. Authentication status alone establishes the login mode. Keep usage credits disabled for subscription-only runs and validate the execution environment separately. [Claude CLI reference](https://code.claude.com/docs/en/cli-reference) · [Claude headless mode](https://code.claude.com/docs/en/headless) · [Claude usage and costs](https://code.claude.com/docs/en/costs)

## Approved live checks

Each CLI ran in its own disposable Git repository with stdin closed. The first turn returned a synthetic marker and the second recalled it using that run's exact session ID. A third run requested a longer reply so the probe could send SIGINT to the owned process group. All three CLIs passed launch and resume. The prompts requested no tools, so these results establish the conversational transport and usage format. Code-job writes and commits still require testing.

| CLI and requested model | Observed result and usage | SIGINT after two seconds |
| --- | --- | --- |
| Codex, `gpt-6.2-sol` | `thread.started` gave the thread ID. The `-o` file held the exact reply. `turn.completed.usage` supplied input, cached input, cache write, output, and reasoning output counts. The captured events did not supply a resolved model field. | Exit 1 after `turn.started`, with no terminal usage event. Record the supervisor signal and usage as unavailable. |
| Antigravity, `gemini-4-neon-low` | The JSON stream supplied `init`, `step_update`, and `result`. The adapter can use the result's conversation ID, resolved model, `SUCCESS` status, reply and usage. | Exit 1 with a generic `ERROR` result and no conversation ID. An in-flight model turn and server-side cancellation remain unverified. |
| Claude Code, `haiku` | The stream supplied `system`, `assistant`, `rate_limit_event`, and `result`. It resolved to `claude-haiku-5-5`. Usage contained input, output, cache creation and cache read fields. A rate-limit event appeared on successful turns, so event presence alone does not indicate a rate-limit failure. Its payload and coverage as an account quota source remain unverified. | Signal sent, followed by a successful result and exit 0. The check did not demonstrate cancellation. Validate the documented SIGTERM path in a future smoke test. |

The launch commands below describe the no-tool smoke profiles. The Antigravity and Claude commands run from the disposable Git directory. Absolute paths and prompt text are supplied as individual arguments by the runner.

```text
codex -a never exec --ignore-user-config -C <repo> -s read-only -m gpt-6.2-sol --json -o <reply-file> <prompt>
agy --sandbox --mode plan --disable-slash-commands --model gemini-4-neon-low --output-format stream-json --print-timeout 45s -p <prompt>
claude --strict-mcp-config --tools '' --permission-mode dontAsk --model haiku --effort low --output-format stream-json --verbose -p <prompt>
```

For resume, insert `resume <id>` before the Codex prompt, `--conversation <id>` before Antigravity's `-p`, or `--resume <id>` before Claude's `-p`. Claude's stream format was checked with `--verbose`. For accounting, retain one final usage record per attempt where available and avoid summing multiple snapshots of the same usage.

## Claude artifact access

Anthropic documents owner-private artifact URLs, the ability to update the same artifact, and reading or replying to eligible comment threads. This installed version exceeds the documented minimum for comments and for publishing from a user-started Remote Control session. The actual manager session's Artifact tool, owner-only access in a second browser session, and comment mapping to a custom HTML element after republish remain unverified. The local CLI probe did not publish any content. The manager should verify these with a synthetic page before relying on the private hand-off. Loopback serving is the planned Phase 1 fallback. [Claude Code artifact guide](https://code.claude.com/docs/en/artifacts) · [Claude artifact sharing](https://support.claude.com/en/articles/9547008-share-artifacts)

## Git and GitHub

`gh auth status --active --no-refresh` succeeded. Help confirms draft creation with an explicit head and base, and marking a PR ready. No remote repository was supplied, so publication rights and GitHub's acceptance of a draft whose only difference is an empty commit remain unverified. Test this on an authorized scratch remote before enabling real claims.

A disposable repository confirmed a clean `git merge-tree --write-tree -z` returns exit 0. A textual conflict and an invalid ref both returned exit 1 on Git 2.53.0. The textual conflict output began with a tree object ID. The invalid ref had no tree and wrote an error to stderr. Verify revisions up front, parse the output, and classify command errors independently of merge conflicts.

## Phase 1 adapter decisions

Phase 1 follow-up found a documented Claude status-line JSON feed with five-hour and seven-day subscription quota windows. It supplies data after the first API response for supported subscription plans. One approved, interactive Haiku turn in a disposable tmux session sent both windows to the receiver on Claude Code 2.1.336. The opt-in receiver preserves unknown, stale and expired states. [Claude status line reference](https://code.claude.com/docs/en/statusline#rate-limit-usage)

- Use the provider CLIs for worker turns. Use Codex app-server over stdio for model discovery and quota reads only. Launch it with bounded timeouts, discriminate JSON-RPC responses by request ID, and allowlist stored quota fields. Preserve the data source, observation time, pool and window, and timestamps where present.
- Use Antigravity's `usage --json` quota source and exact listed model IDs or verified model and effort pairs. Treat disabled and absent buckets explicitly. Keep local reservations separate from reported quota for both providers.
- Use a Claude subscription-authenticated headless profile. Record configured model and effort independently of the effective model emitted by a turn. Until a supported programmatic account snapshot is verified, preserve unknown or stale quota and apply the configured manager reserve and admission policy.
- Require acceptance checks for edits, local commits, and denied publication in a temporary linked worktree before declaring a code-worker permission profile ready. Treat the Codex Bubblewrap failure as a host prerequisite for that smoke test. Keep runner-side Git and GitHub publication separate from the worker profiles.
- Record launch, exit, provider terminal status, and the availability of telemetry independently. Supervise a newly created process group and confirm owned process identity before signaling it. Use exact session IDs for corrections. Use captured provider diagnostics and stable codes or event types where available.

## Claude report pilot

An approved report-only run on Claude Code 2.1.336 reached dispatch and collection with Claude Haiku 5.5. It returned a valid four-line reply and token telemetry. Claude denied Read and Glob on the detached snapshot because it was outside the session's working directories. The job was left unaccepted. The adapter now adds that snapshot as a working directory, denies edits there, and uses the Edit rule to permit writing the single report file. [Claude Code permission rules](https://code.claude.com/docs/en/permissions)

The second approved pilot passed end to end. Haiku read the detached snapshot and wrote the report. The runner checked all three fixture values independently, collected the structured reply and usage, and verified that the snapshot was clean. Acceptance stored a versioned report and removed the detached worktree. The pilot used a local Git origin.

## GitHub code pilot

On the authorized private scratch repository, GitHub accepted a draft pull request whose branch contained only the empty claim commit. Claude Haiku 5.5 then wrote the scoped Python file in the linked worktree. Claude Code denied a Bash heredoc that attempted to write the file. The worker wrote it with its file tool and returned an incomplete reply without attempting the allowlisted `git add` or `git commit` commands. The file passed an independent test in a separate directory. Agent Runner blocked verification on the incomplete reply and dirty worktree, and the draft remained at the claim commit.

An approved retry on a fresh branch passed the worker-commit and readiness checks. Claude used the file tool and ran the two allowlisted Git commands separately, producing a commit and a clean worktree. Collection initially rejected a parenthetical note after `TESTS: none`. The parser fix and the explicit saved-reply reparse recovered the original attempt without another model call. Independent tests and scope verification passed. GitHub reported the verified head shortly after the push, and Agent Runner marked the pull request ready. After the human merge, Agent Runner confirmed GitHub's merged state, removed the second worktree, preserved the first draft's worktree, and returned the same completion record on a repeated check.

## Antigravity report pilot and Codex host check

Antigravity 1.5.25 completed an approved report-only job in the scratch project using `gemini-4-neon-low`. Its scoped session read the detached snapshot and wrote a report without a terminal command. Agent Runner collected the structured reply and token usage, passed independent checks of the report, verified the source was clean, accepted the versioned artifact, and removed the worktree. The native Gemini bucket admitted the job while the separate third-party weekly bucket was exhausted. A later full-auto linked-worktree code pilot also passed, as detailed below. [Antigravity permission rules](https://antigravity.google/docs/permissions/?tab=cli)

Codex CLI 0.174.0 returned both quota windows in the scratch project. Its protected `/bin/true` preflight failed with Bubblewrap's loopback `RTM_NEWADDR` permission error. The installed legacy Landlock feature also failed because this build requires Bubblewrap to isolate app-server sockets. An isolated user/network namespace probe was denied at UID mapping. Agent Runner now checks protected startup before spending a Codex worker turn. The scratch Codex profile remains configured for quota reads, with worker execution pending a compatible host.

The first Antigravity code attempt wrote the requested file, then headless `accept-edits` denied
its self-test command and the worker stopped before Git. Although the stream ended with transport
status `SUCCESS`, its result contained a denied action and an empty reply. Agent Runner now
classifies this as a permission failure and preserves the denied command from the step event.

A retry with `--dangerously-skip-permissions` and `--sandbox` completed the self-check, ran
`git add` and `git commit` separately, and committed only the scoped file. The first verify
reported a failure because the worker used a free-form `STATUS` sentence instead of a success
token accepted by the verifier. A reply-only follow-up used `STATUS: done`; independent tests,
scope and clean-worktree checks then passed, and the human merged the PR. The brief now names
the accepted success tokens. It also asks Python self-checks to use `python3 -B` so they do not
leave bytecode caches in the worktree. Full-auto approves every tool permission, while the CLI's
terminal sandbox remains enabled. Use this profile only for trusted work in disposable worktrees.
