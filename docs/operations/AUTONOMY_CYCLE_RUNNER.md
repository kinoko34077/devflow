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
           "--claude", "<absolute claude executable>", "--cwd", "<absolute checkout the turn works in>"]
}]}
```

2. Validate, then register the instance. Run from the devflow checkout.

```sh
python -B -m tools.local_autorunner check --state-dir <state>
python -B -m tools.local_autorunner cycle --state-dir <state> --instance claude-main --event mode --participation auto
```

3. The existing launcher calls `python -B -m tools.local_autorunner tick --state-dir <state>`.

The fixed-job example deliberately runs one turn. AutoRunner's timeout can
kill a running turn and leave its reservation unknown. Its dispatch lock also
covers the job's lifetime. Do not configure `--continuous` in a timed fixed
job.

Every mode asks the turn to answer exactly `CYCLE_HOLD` when no eligible work
can be selected. The adapter then records the reservation as idle and returns
`IDLE`: it does not advance the linear count or consume a pending reassessment,
and it starts no further turn in that invocation. The next authorized periodic
check may discover new work. The marker is not a task acceptance receipt.

For an already authorized launcher that does not impose a terminating timeout
or hold the shared runner lock, `--continuous` starts the next turn immediately
after success and stops on failure, unknown outcome, `IDLE`, or manual/stopped
mode after the current turn. No such launcher is installed by this procedure.
`--max-runs N` remains available for bounded runs. Check any interrupted
reservation before reporting its outcome.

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

The job record holds only the exit code, not the adapter's status text.
Exit 0 covers `SUCCESS`, `IDLE`, `PAUSED` and `BUSY`, so it does not show that
a turn did any work. Success means the turn ended normally, not that the work
was accepted.

`--participation manual` or `stopped` prevents the next run. It does not
interrupt a running one.

## A job that stays FAILED

Read the cycle status.

- `active` is `null`: nothing is reserved. Check the login and settings
  (`AUTH_BLOCKED`) or the last failed turn.
- `active` is not `null` and no adapter is running: the outcome is unknown
  (`UNKNOWN_RESERVED`). This includes a job killed at its timeout. First check
  what that run actually did and that its process has ended. Then report the
  verified outcome with the reserved values:

```sh
python -B -m tools.local_autorunner cycle --state-dir <state> --instance claude-main \
  --event success --run-id <active.run_id> --generation <active.generation>
```

Use `--event failure` for a failed turn. Use `--event idle` only for a verified
explicit hold; it does not advance the linear count. Never report an outcome
you have not verified, and do not edit `state.json` to release a reservation.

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
source fetch or validation service in this selector. No live runner publisher
is established in this procedure.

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
