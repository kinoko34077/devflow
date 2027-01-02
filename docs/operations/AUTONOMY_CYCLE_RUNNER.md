# Autonomy cycle — fixed-job operator runbook (#1416)

How to run the shared cycle (`tools.local_autorunner cycle`) with the headless
Claude adapter (`tools.claude_cycle_adapter`) from an existing AutoRunner job.
The module docstrings and code remain authoritative. This page grants no
permission, credential, paid use or schedule installation.

Checked with a stand-in CLI on Linux only. A real `claude` run, Windows
Scheduled Task use and continuous operation are not verified.

## Setup

1. Choose an existing state directory with an absolute path outside every Git
   worktree. Put `jobs.json` there:

```json
{"schema_version": 1, "jobs": [{
  "id": "claude-cycle",
  "enabled": true,
  "schedule": {"type": "interval", "minutes": 3},
  "cwd": "<absolute devflow checkout>",
  "timeout_minutes": 50,
  "argv": ["<absolute python executable>", "-B", "-m", "tools.claude_cycle_adapter",
           "--state-dir", "<absolute state directory>", "--instance", "claude-main",
           "--claude", "<absolute claude executable>", "--cwd", "<absolute checkout the turn works in>",
           "--github-repo", "kinoko34077/devflow"]
}]}
```

Without `--github-repo` a turn cannot read or write GitHub, so nothing it does
leaves the machine (see below for what it allows). The turn's checkout must be
a different one from the checkout that runs the adapter, or the turn is not
offered the merge command.

2. Validate, then register the instance. Run from the devflow checkout.

```sh
python -B -m tools.local_autorunner check --state-dir <state>
python -B -m tools.local_autorunner cycle --state-dir <state> --instance claude-main --event mode --participation auto
```

3. The existing launcher calls `python -B -m tools.local_autorunner tick --state-dir <state>`.

### Keeping the adapter's source on `main` (optional)

A merged adapter change reaches this job only after its source checkout moves.
The existing release publisher below covers `tools/local_autorunner.py` alone,
so the adapter is updated by git. Add this job **before** the cycle job, with
`<source clone>` as the cycle job's `cwd`:

```json
{"id": "adapter-source", "enabled": true,
 "schedule": {"type": "interval", "minutes": 3},
 "cwd": "<source clone>", "timeout_minutes": 5,
 "argv": ["<absolute git executable>", "pull", "--ff-only", "origin", "main"]}
```

- One tick runs due jobs in list order under one lock, so the source does not
  change while a turn that this tick started is running.
- `<source clone>` is used for nothing else: on `main`, without local changes,
  and not the checkout the turn works in. Do not use a checkout whose runner
  file is pinned by a fixed unit.
- A failed or non-fast-forward pull is recorded as `FAILED` and leaves the
  previous source in place; the cycle job still runs it.
- Adding this job means that whatever is merged to `main` runs unattended at the
  next tick. That is the operator's decision.

The fixed-job example deliberately runs one turn. AutoRunner's timeout can
kill a running turn; the next tick records that run as failed and goes on. On Windows the adapter joins
a kill-on-close Job Object, so that its child processes end with it. If it could not
(`children_not_bound=1`), or an earlier version reserved the run, the reservation stays
`UNKNOWN_RESERVED` there (see the recovery steps below). The job's dispatch lock also
covers its lifetime. Do not configure `--continuous` in a timed fixed
job.

To start the next turn as soon as one ends, add `"--chain-minutes", "20"` to
`argv`. It behaves like `--continuous`, but starts no new turn once that many
minutes have passed. Keep it well below `timeout_minutes`: the last turn may
still run for the remaining time, and one that outlives the timeout is killed
and recorded as failed. The runner lock is held for the whole chain, so other
jobs, including the source update, wait until it ends. Each turn uses the
subscription's allowance.

Every mode asks the turn to answer exactly `CYCLE_HOLD` when no eligible work
can be selected. The adapter then records the reservation as idle and returns
`IDLE`: it does not advance the linear count or consume a pending reassessment,
and it starts no further turn in that invocation, except that `--continuous`
follows the first held linear turn with one reassessment turn and stops only if
that holds too. Another such reassessment needs a successful linear turn first. The next authorized periodic check may discover new work. The marker is not a task acceptance receipt.
The Claude adapter reads the final line, so a reason written above the marker
still counts as a hold.

For an already authorized launcher that does not impose a terminating timeout
or hold the shared runner lock, `--continuous` starts the next turn immediately
after success. A failed linear turn is followed by one reassessment, so one bad task
does not stop independent work. It stops on a second failure before a linear turn
succeeds, unknown outcome, a held reassessment, or manual/stopped mode after the
current turn. No such launcher is installed by this procedure.
`--max-runs N` remains available for bounded runs. Check any interrupted
reservation before reporting its outcome.

A turn can end normally after the CLI refused some of its tool calls. The
adapter writes `permission_denials=<count> tools=<names>` to stderr and, after a
linear turn, requests a reassessment. Permissions stay as the host configured
them. A headless turn cannot answer a permission prompt: unless the host already
allows the reads and writes the work needs, it ends as a hold (#541
c8278735678). A hold after a refused call returns `IDLE_DENIED` with a non-zero
exit, so the fixed job does not show the stall as a success.

A headless turn that cannot read GitHub ends without work. The owner approved
(2027-01-01) one read command for it: `--allow-devflow-read` (or
`run_cycle(..., allow_devflow_read=True)`) allows only
`<runner's Python> -B -m tools.devflow_read_cli`. It is off by default and grants no write.

The owner approved GitHub reads and result writes for this direct loop on
2027-01-01 (#541), with a signature on every write. To enable it for a job, add
`--github-repo <owner>/<name>` to its `argv`. That turn alone gets allow rules
for local edits, single-file removals, commits, `claude/` branch pushes and `gh api` on that
repository's `issues`, `pulls` and `commits` paths, plus the failed CI log of that
repository so the turn can read why CI failed (owner, 2027-01-01), and is told to end every
write with `Signed: Claude Code headless <instance> <run_id>`. The host settings
are not changed. Test execution is not allowed; CI runs the tests. The rules
match command prefixes and are not a sandbox: `gh api` on those paths also
accepts other methods and can attach local files, so keep the checkout and the
account free of anything that must not be published.

The turn is also told to check the open PRs signed by its instance before new
work. It is told to leave work that an open PR already covers, and to list
recently closed PRs, because a merge closes no Issue. The owner approved (2027-01-01) that the loop merges its own PR after a
clean review by another system and passed checks. It does so only through
`tools/loop_merge.py`: an open, ready `claude/` branch to `main`, signed by the
loop, with a verified clean Codex review of the exact head, passed `verify` and
`pr-owner-metadata`, and only adds or modifies Markdown under `docs/` or
`features/`, or code the owner also admitted (2027-01-01): `tools/*.py` and
`tests/test_*.py` that do not judge, merge, publish, authenticate or run in a
workflow, nor a test that imports or names such a module (see `_admitted` in that file). Just before merging, the helper resolves the review threads that
Codex opened, because its clean review of the head supersedes them; other
threads stay and block the merge. The comparison uses the current `main` ref, not the
PR's recorded base, and the helper judges again right before it writes. Gates and what they import, modules that workflows or procedure documents run, sensitively
named modules, workflows, removals, renames and everything else are left for
another merger. Undo a merge with a
revert PR. The owner decided (2027-01-01) that the admitted Markdown includes the
procedure and policy documents: for these self-merges the clean review and
passed checks are enough, with no separate confirmation per change. The command is offered only when the
runner's source checkout is separate from the checkout the turn works in. Raw
`gh api .../merge` stays refused. With or without `--github-repo`, the turn
after a recorded failure is told to look for unfinished changes in the checkout
before new work.

### Publishing a turn's local commits

Without `--github-repo`, a turn's local commits stay in the checkout. A
publisher that holds GitHub write access can check them and open a PR, ready for review so that CI and review start:

```sh
python -B -m tools.local_result_publication check --cwd <checkout>
python -B -m tools.local_result_publication publish --cwd <checkout> \
  --repository <owner>/<name> --issue <owning issue> --reviewed-head <full SHA>
```

Every published commit must be linear and signed, change only
regular text files under `tools/`, `tests/`, `docs/` or `features/` (deleting
files there is allowed), and add no recognized token, private key, personal
path or email. One publication carries at most 20 commits, 20 files and 512 KiB
of added text.
The checkout may be behind `main`: `publish` fetches the current `main` itself
and checks every commit the push adds to it.
After `PUBLISHED`, give the next turn a new clone of current `main`. A checkout
reused after its result was squash-merged stacks on the old commits, and
`publish` then answers `CONFLICTS_WITH_MAIN` when they no longer merge.
`publish` takes the base from the repository's current `main`, checks and pushes
from an empty repository that only borrows the checkout's objects, and pushes
exactly the checked commit to `claude/direct-<sha>`. Run it from trusted code,
not from the checkout; its own global Git configuration is trusted. The
patterns cannot recognize arbitrary private text, and a `PASS` is neither review
nor acceptance: required CI, independent review and merge rules still apply.
`--reviewed-head` names the exact commit that someone other than its author has
read for private text. The caller must also match that commit to the turn it
retained (run ID and generation); the signature line alone does not prove it.
Before writing, `publish` reads the branch and its PRs: one exact PR is only
reported, and anything partial or different is `HOLD_EARLIER_ATTEMPT`.
Nothing runs it automatically, and it adds no permission to a turn.

The adapter requires an existing `claude.ai` subscription login. API key or
provider overrides, in the environment or Claude settings, give `AUTH_BLOCKED`.

### Pinning a model for one instance

Add both `--model <full model ID>` and `--effort <level>` to that job's `argv`.
Without them nothing changes. With them the adapter passes both flags, sets the
effort, subagent-model, no-fast-mode, no-fallback and no-background-call
variables for the child only, and:

- returns `MODEL_BLOCKED` without reserving when a settings file sets one of
  those variables differently, configures `fallbackModel`, or has a
  `maxEffortLevel` below the pinned effort;
- records a failure, switches the instance to `manual` and returns
  `MODEL_MISMATCH` when a successful result's `modelUsage` is not exactly the
  pinned ID. Check the run, then set `auto` again.

This rests on the documented CLI options and has not been checked with a real
`claude` run. Managed policy delivered outside local files is not inspected, and
the effort actually applied is not reported back.

## Observe and stop

```sh
python -B -m tools.local_autorunner status --state-dir <state>
python -B -m tools.local_autorunner cycle --state-dir <state> --instance claude-main --event status
```

The job record holds only the exit code. The adapter's last status (for example
`AUTH_BLOCKED`) and its time are in `claude-<instance>.last-status.json` in the
state directory; a `BUSY` tick does not replace it.
Exit 0 covers `SUCCESS`, `IDLE`, `PAUSED`, `BUSY` and `LIMITED`, so it does not
show that a turn did any work. Success means the turn ended normally, not that
the work was accepted.

A Claude turn refused by the five-hour usage limit, with a verified stated
reset time, is recorded as failed. Until that reset, ticks return `LIMITED`
without a login check or model launch; afterwards the next eligible scheduled
tick can resume under the existing auth and model checks. If the reset evidence
cannot be saved, only that instance is switched to `manual`; set `auto` again
by hand when appropriate. If the refused turn used a model other than the pinned
one, the instance is switched to `manual` and returns `MODEL_MISMATCH`.
Other limit messages are ordinary failures.

`--participation manual` or `stopped` prevents the next run. It does not
interrupt a running one.

## A job that stays FAILED

Read the cycle status.

- `active` is `null`: nothing is reserved. Check the login and settings
  (`AUTH_BLOCKED`) or the last failed turn.
- `active` is not `null`: for the Claude adapter, nothing to do. The next tick
  records a finished or killed run as failed (`abandoned_run_id=`) and the
  following turn reassesses and checks what it left. While a child of that run
  is still alive it keeps the adapter lock, so the tick stays `BUSY`. On Windows
  this holds for a run whose ID starts with `claude-adapter-job-`; for any other
  run the adapter stays `UNKNOWN_RESERVED`; check the process ended, then report it
  with the command below. For a reservation made by
  another launcher, that launcher reports it:

```sh
python -B -m tools.local_autorunner cycle --state-dir <state> --instance claude-main \
  --event failure --run-id <active.run_id> --generation <active.generation>
```

Never report success you have not verified, and do not edit `state.json`.

## Existing Claude Cloud session

A running Claude Code cloud session can take part without a job or adapter. It
continues through its own scheduled check-ins.

1. Once per container, make a state directory outside every Git worktree,
   write `{"schema_version": 1, "jobs": []}` to its `jobs.json`, and register
   with `cycle --instance claude-cloud-<role> --event mode --participation auto`.
2. At each wake, read `--event status`, then `--event begin --run-id <unique>
   --generation <current>`. Start work only on `RESERVED` and follow the returned
   instruction (`LINEAR` or `REASSESS`).
3. When that unit of work ends, report it with `--event success` (or `failure`,
   `idle`) `--run-id <reserved run id> --generation <reserved generation>`.
4. After `success`, if another eligible item is known, `begin` it at once. The
   scheduled check-in is for resuming, not a delay between items. Waiting on CI,
   review or a reply is not a reason to stop while independent work remains.

The shared instruction carries the user's LINEAR/REASSESS phrases and the
development-principle entry points. The worker interprets them and chooses
genuine work from relevant owner records within its authority. Do not treat
the absence of a new request or an incomplete view as proof that no independent
work remains. Report `idle` only when no eligible work can proceed, and preserve
the reason in the existing owning record. An unfinished reassessment remains
due after `idle`; do not add a separate selection or interpretation service.

The state lives in the container. After the container is reclaimed, the old
reservation can no longer be seen. Before registering again, check the owning
Issue's Execution Sessions, claims and results for unfinished work or an unknown
effect from the earlier run, and do not reissue or repeat it. The completion
count and threshold then start over.

## Existing native Codex caller

### Fixed job

The shared `tick` can start Codex with a job like the Claude one:

```json
{"id": "codex-cycle", "enabled": true,
 "schedule": {"type": "interval", "minutes": 3},
 "cwd": "<source clone>", "timeout_minutes": 50,
 "argv": ["<absolute python executable>", "-B", "-m", "tools.codex_cycle_adapter",
          "--state-dir", "<absolute state directory>", "--instance", "codex-main",
          "--codex", "<absolute codex executable>", "--cwd", "<absolute checkout the turn works in>",
          "--chain-minutes", "20"]}
```

As for Claude, a turn that follows a hold or a known failure is told so. After a turn refused for the account's usage limit, ticks start nothing (status `LIMITED`) until Codex's status-only RPCs show ordinary use is allowed again without paid credits. The time in the refusal message is not used: once a status call returns an official future reset time, no further status call is made before it. If the refusal evidence cannot be saved, only that instance is switched to `manual` and starts nothing until `cycle --instance codex-main --event mode --participation auto` is run again. Register `codex-main` as in Setup. Without `--chain-minutes`, one tick runs one `codex exec --json` turn. With it, known successful turns continue immediately within the selected start window. An idle or failed linear turn gets one reassessment, and only a later successful linear turn allows another. An idle or failed reassessment, a second idle or failed linear turn before that, an unknown result, a usage limit, stop or busy state ends the chain. The window never interrupts an active turn. Choose a window well below the job timeout: the final turn can still be killed by that timeout. Enable only within the existing usage authorization.
The turn can do only what that account's Codex configuration already allows
(its default sandbox is read-only); this job adds no option. Each turn uses the
subscription's allowance, so adding the job is the operator's decision. A turn
whose outcome is unknown, or that was killed, stays reserved until the next
tick finds its lock free, records it as failed and starts the next turn. A
reservation left by an earlier version of the entry stays `BUSY`. On
Windows that happens only for a run bound to the adapter's job; any other stays
`BUSY` until it is reconciled. A job added to the file is not evidence that it ran.

### Material scope and reading a result

`--material-scope` is an opt-in for one known public devflow goal, given as JSON:
`{"goal_issue": 1416, "sections": [["<H2>", "<H3>"]], "source_paths": ["tools/<file>.py"]}`.
`sections` names the goal text when the Issue has no typed goal block. A turn
runs only when that text, those files, the scope or the supplied
`--owner-context` changed, or after a usage limit has cleared, and it runs with
`--sandbox read-only`. Without a model call, a tick returns:

- `MATERIAL_BASELINE`: the current material was only recorded.
- `NO_CHANGED_INPUT`: nothing relevant changed.
- `MATERIAL_UNKNOWN` (exit 1): the material could not be observed, or the last
  record in `codex-<instance>.last-result.json` cannot be matched to the last turn.

`MATERIAL_UNKNOWN` covers different causes, and most of them are meant to hold.
Find the cause first, and leave the metadata alone while fixing it:

- A failed GitHub read can clear on a later tick.
- A closed Owner Issue, a `sections` or `source_paths` entry that no longer
  matches, or an unverifiable identity is fixed in the scope or its source.
- A later known ordinary terminal is re-baselined by the adapter itself.

Only a record that still cannot be matched to the last turn (for example a
`PENDING` one) is a reason to set `codex-<instance>.last-result.json` aside:

1. Set the instance to `manual` so that no next run starts, and confirm that no
   job or process of it is still running. `active: null` read once is not enough.
2. Match the recorded run ID, generation and outcome with the cycle state and the
   retained output, and settle any unfinished reservation as under Manual
   lifecycle. While the effect of that run is unknown, leave the file.
3. Keep a copy of the metadata and retained output, record the decision in the
   owning Issue, then move the `.json` file aside.
4. Restore participation and confirm that the next tick returns
   `MATERIAL_BASELINE`. It proves nothing about the earlier run, which
   `read-result` can no longer read, and any usage-limit reset or hold reason in
   the file is no longer applied.

With a material scope, an unfinished reservation is not recorded as failed by the
next tick: the tick returns `UNKNOWN` until it is reconciled as under Manual
lifecycle.

The last successful ordinary turn's final message can be read without a launch:

```sh
python -B -m tools.codex_cycle_adapter read-result --state-dir <state> --instance codex-main --run-id <run ID> --generation <generation>
```

It returns a body only for the current `SUCCESS` whose retained output still
matches its record, and exits 1 when it cannot tell. The text is a result to
read, not an approval.

### Manual lifecycle

An already authorized Codex caller can use the same cycle instance lifecycle.
There is no native Codex fixed job installed by this runbook. Check the actual
existing subscription/usage allowance and exact model, genuine current task,
source/Owner context, and absence of an active duplicate **before** reserving
a new run. Do not retrospectively reserve an already completed inference.

Register/observe/reserve with the existing `local_autorunner cycle` commands
above, using the chosen Codex instance and unique run ID; launch only on
`RESERVED`. Pass the returned instruction to the existing native
`codex exec --json` call, retaining its exact stdout JSONL and exit code.
For an ordinary native turn append: `Only if no independent eligible work can proceed now, after checking the unfinished items in the owning records, record the reason in the owning record when possible, then return exactly CYCLE_HOLD as the final response. Do not use that response after completing work.` If using the existing structured source-replacement schema instead, require `edits: []` with the reason in `summary` when no justified change is available; do not request the plain-text marker in that mode.
At the existing native output-retention boundary, the trusted caller invokes:

```python
from tools.codex_cycle_adapter import record_native_terminal

terminal = record_native_terminal(
    state_dir, instance, run_id=run_id, generation=reserved_generation,
    retained_stdout=existing_native_stdout_path, returncode=exit_code,
    source_replacement=uses_existing_source_replacement_schema,
)
```

The caller correlates the retained bytes and exit status to the exact reserved
process. The adapter uses the existing cycle state and returns `RECORDED`
with its next kind, `DUPLICATE`, `BUSY`, or `UNKNOWN`. It never starts a new
process. Retry only the same verified terminal event on lock contention, not
the model call. Unknown terminal evidence stays reserved; an explicit hold
or the existing structured source-replacement no-edit result records idle
without increasing the linear count. Candidate bytes still require the
existing independent Oracle/Owner/PR path.

A reservation that no `codex-cycle` tick recovers (see Fixed job above), such as
one from the manual lifecycle or a source-once run, is not released by a later
tick while its terminal stays unknown, for example after its process was stopped
before `turn.completed`. Whoever operates the host reconciles it: confirm that
the reserved run's process tree has ended, then record `cycle --event failure`
once with that run ID and generation. Do not resend the turn or accept its
output, and record the evidence in the owning Issue. While the process cannot be
shown to have ended, leave it.

After a known terminal, an already
authorized caller may select the next distinct eligible task immediately,
checking mode and existing authorization again; manual/stopped prevent the
next reservation. No new scheduling, permission, model or paid usage is
granted here.

### One-shot caller for an already approved request

`tools.codex_cycle_adapter.run_authorized_source_once` does the reservation,
retention, single launch and terminal recording above in one call, so a trusted
operator does not call `record_native_terminal` by hand. It takes the prepared
source with its preauthorized SHA256, a stable one-use run ID, the observed
generation and a `revalidate_authority` callback; it acquires no grant or claim.
Participation must already be `auto`. The default call asks for a structured
source replacement. Pass `advisory_reassessment=True` only when `REASSESS` is
due, for a plain read-only decision. For a due `LINEAR` step where no W target
has yet been selected, `advisory_discovery=True` uses the same existing read-only,
no-tool call with preauthorized current public Owner, Issue, PR and source
observations rather than edit inputs. The AI chooses one concrete needed task,
its actual references and proposed paths, or returns CYCLE_HOLD. A completed
advisory is native analysis evidence only: the selected task and paths must go
through the existing exact source/authority/duplicate qualification before any
edit request. Do not add a separate selector, broaden tool or network access, or
interpret a proposal as permission to act. The existing receipt identifies the
advisory mode; an idle/unknown result never proves productive work. Do not retry
the same request under another run ID. After `UNKNOWN_RESERVED`, read the retained evidence (see
`read_retained_native_terminal`) instead of launching again.

No standing production caller of this function is in the repository: selecting
the Owner source and supplying the authority check remain the existing trusted
manager's work.

## Source update of the fixed AutoRunner itself (source-only)

The existing host timer remains the sole wake source and the existing
`jobs.json` / `state.json` / locks remain the sole runtime state. The fixed
unit may eventually use the thin `tools/local_autorunner_release.py` selector
instead of changing the two source pins on every approved version. This source
candidate does not install or modify a unit, register a job, or grant an
execution permission.

An operator must separately approve the exact runner source scope, protected
publisher/root and original immutable fallback; the publisher must establish
the existing formally reviewed main, post-main Required CI and Owner adoption
for that scope. The MCP updater's read-only active marker alone is not this
admission, and the F manager's current fixed closure is not extended by this
candidate. The release root uses the existing verified tree marker and
rollback contract (DEVFLOW_MCP_LOCAL_RELEASE.md), without a second scheduler,
source fetch or validation service in this selector. The source-only publisher is also provided below; no live runner publisher
is installed or enabled by this procedure.

For the separately approved one-time protected host configuration only, the
fixed command shape is:

```sh
<existing isolated Python> -I -B <protected source>/tools/local_autorunner_release.py \
  --release-root <runner-owner-approved verified release root> \
  --fallback <current pinned tools/local_autorunner.py> \
  --fallback-sha256 <current script SHA256> \
  --runner-python <existing runner Python> --state-dir <existing state>
```

The selector only starts the ordinary `tick` with the same state and its
normal lock. It uses the existing release integrity check and verifies that
selection and rollback generation remain stable. An unavailable or invalid
candidate never executes; the independently pinned original runner is the
explicit pre-launch fallback so existing maintenance can continue. If that pin
is invalid no runner starts. Once a runner has been selected for execution,
its failure is never a reason to retry the old runner in the same tick.

The invoking protected Python must already provide the existing release
manager dependencies. Validate that environment and the current registry,
fixed scope, unit CAS/rollback and normal natural tick before retiring the old
manual pin-update procedure. The existing unit and old source are unchanged by
this source-only change.

### Existing-release publisher for the fixed runner scope

The fixed publisher `tools.local_autorunner_source_publisher` uses the same
GitHub review/Owner metadata, exact post-main Required CI, local Git merge-tree
comparison, and release-manager lock, integrity, install, marker and rollback
operations. It checks only actual first-parent changes to
`tools/local_autorunner.py` after the known selected source. If the runner bytes
are unchanged, it does not repeat review/CI/Owner proof or publish a new marker.
A real source change is bound to the unique native merged PR, independent exact
head review, actual parent/tree and full binary reviewed delta, and Required CI.
No separate per-PR release comment is required; to stop an update, use the
release manager's existing hold. Source admission does not confer new execution
authority.

This source publisher may be attached to the existing local maintenance entry
only after the operator approves that separate fixed scope. Its root must be
an existing user-private canonical directory named `autorunner-reviewed-releases`
and must never be the F or MCP release root. The published tree contains only
`tools/local_autorunner.py`; the original runner commit and script hash are
pinned to the known accepted fixed unit. No new scheduler, queue, credential,
repo write or model invocation is needed. The ordinary candidate `check`
command validates the existing registry without executing any job.

For that approved protected configuration, the publisher command shape is:

```sh
python -B -m tools.local_autorunner_source_publisher check \
  --release-root <existing approved autorunner-reviewed-releases root> \
  --repo <existing trusted Git clone> --fallback <current pinned runner path> \
  --fallback-sha <accepted current runner commit> --fallback-sha256 <script SHA256> \
  --runner-python <existing runner Python> --state-dir <existing state>
```

The existing approved local operator can use the same fixed command with
`status`, `rollback` or `resume` in place of `check`; the automatic entry
must only invoke `check`. A failed or unavailable source proof does not change
selected bytes, start a candidate or force a retry of a job. Existing hold and
rollback semantics are retained. Switching the protected unit to the selector
above and installing the fixed publisher invocation are separate, one-time
operator-approved changes. No real host activation is claimed by this source.
