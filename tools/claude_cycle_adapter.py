"""Run the headless Claude CLI under the shared autonomy cycle (#1416).

The shared cycle in tools.local_autorunner counts runs and chooses LINEAR or
REASSESS; this adapter only reserves a run, passes the returned instruction to
an already authenticated `claude -p`, and reports what the CLI itself proved:

- a result object with subtype "success" and is_error false, exit 0: success
- a result object that declares an error: failure
- anything else (killed, no result, unparseable): unknown, stays reserved

Success means the turn ended normally, not that its work was accepted; CI and
review stay with the owning Issue/PR. After an unknown result, check what the
run did and report it with `local_autorunner cycle --event success|failure`.

A `--cloud` follow-up only acknowledges queueing, so it is never proof of a
finished turn and is not supported here.

The adapter adds no permission, model, credential or schedule of its own.
Register the instance first (`cycle --event mode --participation auto`).
An existing fixed AutoRunner job may invoke it; switching participation to
manual or stopped ends the loop before the next run.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
import uuid

from tools import local_autorunner as runner


def _command(state_dir, instance, event, **kwargs):
    # state.lock is held only for one short read/write; the contract says retry.
    deadline = time.monotonic() + 5
    while True:
        result = runner.cycle_command(state_dir, instance, event, **kwargs)
        # BUSY with "state" means a run is already reserved, not a lock clash.
        if result["status"] != "BUSY" or "state" in result or time.monotonic() >= deadline:
            return result
        time.sleep(0.05)


def classify(returncode, stdout):
    """Return "success", "failure" or None (unknown) for one CLI run."""
    try:
        result = json.loads(stdout)
    except ValueError:
        return None
    if type(result) is not dict or result.get("type") != "result":
        return None
    if result.get("is_error") is True:
        return "failure"
    if returncode == 0 and result.get("subtype") == "success" and result.get("is_error") is False:
        return "success"
    return None


def _launch(argv, cwd):
    done = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", check=False)
    return done.returncode, done.stdout


def run_cycle(state_dir, instance, claude, cwd, *, extra=(), max_runs=1, launch=_launch):
    """Run up to max_runs successive turns and return the last status."""
    status = "NOT_STARTED"
    for _ in range(max_runs):
        observed = _command(state_dir, instance, "status")
        if observed["status"] != "OBSERVED":
            return observed["status"]
        run_id = "claude-" + uuid.uuid4().hex
        reserved = _command(state_dir, instance, "begin", run_id=run_id,
                            generation=observed["state"]["generation"])
        if reserved["status"] != "RESERVED":
            return reserved["status"]
        generation = reserved["state"]["active"]["generation"]
        argv = [claude, "-p", reserved["instruction"], "--output-format", "json", *extra]
        try:
            outcome = classify(*launch(argv, cwd))
        except OSError:
            # The process never started, so the failure is known.
            outcome = "failure"
        if outcome is None:
            return "UNKNOWN"
        recorded = _command(state_dir, instance, outcome, run_id=run_id, generation=generation)
        if recorded["status"] != "RECORDED":
            return "UNKNOWN"
        status = outcome.upper()
        if outcome == "failure":
            break
    return status


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--state-dir", type=Path, required=True)
    p.add_argument("--instance", required=True)
    p.add_argument("--claude", required=True, help="Absolute path of the claude executable")
    p.add_argument("--cwd", type=Path, required=True, help="Checkout the turn works in")
    p.add_argument("--max-runs", type=int, default=1)
    p.add_argument("claude_args", nargs="*", help="After --, passed to claude unchanged")
    args = p.parse_args(argv)
    state_dir = args.state_dir
    if not state_dir.is_absolute() or not state_dir.is_dir():
        p.error("--state-dir must be an existing absolute directory")
    state_dir = state_dir.resolve()
    if any((parent / ".git").exists() for parent in (state_dir, *state_dir.parents)):
        p.error("state must be outside Git worktrees")
    if not Path(args.claude).is_absolute() or not args.cwd.is_dir() or args.max_runs < 1:
        p.error("invalid --claude, --cwd or --max-runs")
    status = run_cycle(state_dir, args.instance, args.claude, str(args.cwd),
                       extra=args.claude_args, max_runs=args.max_runs)
    print(json.dumps({"status": status}))
    return 0 if status in ("SUCCESS", "PAUSED", "BUSY") else 1


if __name__ == "__main__":
    sys.exit(main())
