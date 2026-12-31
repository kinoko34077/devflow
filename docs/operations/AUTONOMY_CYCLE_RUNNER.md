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
           "--claude", "<absolute claude executable>", "--cwd", "<absolute checkout the turn works in>", "--continuous"]
}]}
```

2. Validate, then register the instance. Run from the devflow checkout.

```sh
python -B -m tools.local_autorunner check --state-dir <state>
python -B -m tools.local_autorunner cycle --state-dir <state> --instance claude-main --event mode --participation auto
```

3. The existing launcher calls `python -B -m tools.local_autorunner tick --state-dir <state>`.

With `--continuous`, the adapter starts the next turn immediately after a
successful turn. It stops on failure, unknown outcome, or manual/stopped
participation after the current turn. Omit the flag for one turn, or use
`--max-runs N` for a bounded number of turns. The existing AutoRunner job
timeout still applies and can interrupt a turn. Its dispatch lock also covers
the job's lifetime, so do not use an unbounded job in a registry shared with
other work. Use an existing dedicated runner only where already authorized;
otherwise retain bounded runs. An interrupted reservation must be checked
before reporting its outcome.

The adapter requires an existing `claude.ai` subscription login. API key or
provider overrides, in the environment or Claude settings, give `AUTH_BLOCKED`.

## Observe and stop

```sh
python -B -m tools.local_autorunner status --state-dir <state>
python -B -m tools.local_autorunner cycle --state-dir <state> --instance claude-main --event status
```

The job record holds only the exit code, not the adapter's status text.
Exit 0 covers `SUCCESS`, `PAUSED` and `BUSY`. Success means the turn ended
normally, not that the work was accepted.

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

Use `--event failure` for a failed turn. Never report an outcome you have not
verified, and do not edit `state.json` to release a reservation.
