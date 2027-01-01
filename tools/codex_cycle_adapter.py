"""Project native Codex JSONL terminal evidence into the existing autonomy cycle.

This is a source/terminal adapter, not a launcher, scheduler or permission gate.
The already authorized caller owns the exact native child process, persistence
of its unmodified stdout, process exit status, reservation identity, and
next-work selection. Never use returned model text as execution authority.
"""
import json
from pathlib import Path

from tools import local_autorunner as runner


def native_outcome(stdout: bytes, returncode: int, *, source_replacement=False):
    """Classify one completed native CLI turn, or None for unproven terminal.

    An explicit no-work response doesn't advance the shared progress count.
    Full nonempty source replacement output only proves native turn success;
    the independent source/oracle/Owner and PR handoff remain separate.
    """
    if type(stdout) is not bytes or type(returncode) is not int:
        raise ValueError("native process evidence required")
    try:
        rows = [json.loads(line) for line in stdout.decode("utf-8").splitlines()
                if line.strip()]
    except (UnicodeError, ValueError, RecursionError):
        return None
    if type(source_replacement) is not bool:
        raise ValueError("source_replacement must be boolean")
    if not rows or any(type(row) is not dict for row in rows):
        return None
    started = [row for row in rows if row.get("type") == "thread.started"]
    turns = [row for row in rows if row.get("type") == "turn.started"]
    terminal = [row for row in rows if row.get("type") in ("turn.completed", "turn.failed")]
    if (len(started) != 1 or rows[0] is not started[0]
            or type(started[0].get("thread_id")) is not str
            or not started[0]["thread_id"] or len(turns) != 1 or len(terminal) != 1
            or rows[-1] is not terminal[0]):
        return None
    if terminal[0]["type"] == "turn.failed":
        return "failure" if returncode != 0 else None
    if returncode != 0 or any(row.get("type") == "error" for row in rows):
        return None
    messages = [row["item"] for row in rows if row.get("type") == "item.completed"
                and type(row.get("item")) is dict
                and row["item"].get("type") == "agent_message"]
    if not messages or type(messages[-1].get("text")) is not str:
        return None
    final = messages[-1]["text"].strip()
    if final == "CYCLE_HOLD":
        return "idle"
    if source_replacement:
        try:
            result = json.loads(final)
        except (ValueError, RecursionError):
            return None
        if (type(result) is not dict or set(result) != {"summary", "edits"}
                or type(result["summary"]) is not str
                or type(result["edits"]) is not list):
            return None
        return "success" if result["edits"] else "idle"
    return "success" if final else None


def record_native_terminal(state_dir: Path, instance: str, *, run_id: str,
                           generation: int, retained_stdout: Path, returncode: int,
                           source_replacement=False):
    """Record one retained terminal in the shared cycle without new state.

    The caller must independently correlate this file to the reserved process.
    A missing, unreadable or unproven terminal leaves the reservation intact.
    The next-kind projection avoids another read; it does not launch anything.
    """
    try:
        raw = retained_stdout.read_bytes()
    except OSError:
        return {"status": "UNKNOWN"}
    event = native_outcome(raw, returncode, source_replacement=source_replacement)
    if event is None:
        return {"status": "UNKNOWN"}
    result = runner.cycle_command(state_dir, instance, event, run_id=run_id,
                                  generation=generation)
    if result["status"] == "RECORDED":
        _, observation = runner.cycle_transition(result["state"], "status")
        result = {**result, "next_kind": observation["next_kind"]}
    return result
