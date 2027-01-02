"""Local fixed periodic and one-shot jobs; no remote input, AI dispatch or Claim authority.

Run the common entry as:
    python tools/local_autorunner.py tick --state-dir ABSOLUTE_LOCAL_DIRECTORY
Use an existing operator-owned jobs.json outside Git worktrees. The OS owns
wake scheduling; this program processes due local jobs and exits. Only use
jobs safe to retry under the existing periodic-slot contract. A one-shot job
ID is reserved once, with no automatic retry, including after an interrupted
start. An operator must resolve uncertainty before admitting a new request. This is not
a sandbox, an execution authorization mechanism, or a durable task queue.
The historical standalone runner.py filename retains its original local default.

The local `cycle` entry records lifecycle events for an existing authorized
launcher using the same state file. Register with --event mode --participation
auto. Read the generation from status, then use --event begin --run-id UNIQUE
--generation CURRENT. Launch only on RESERVED, using its instruction and
returned generation. Report only a verified terminal result with --event
success|failure|idle --run-id UNIQUE --generation RESERVED_GENERATION. On BUSY,
retry the same event; never launch on STALE or an unknown result. An explicit idle terminal ends the reservation without advancing progress. Unknown
results remain reserved for recovery. For verified GitHub comment terminals,
pass both --source-comment-id and --terminal-comment-id with success; the
source is consumed once across instances in the existing state file.
Use --event reassess for an early review. Mode changes do not interrupt work.
This entry neither launches processes nor grants execution authority.
"""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import sys
import time
import signal

if os.name == "nt":
    import msvcrt
else:
    import fcntl

ROOT = Path(__file__).resolve().parent

def now():
    return dt.datetime.now().astimezone()

def stamp(t):
    return t.isoformat(timespec="seconds")

def load(path, default):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else default

def save(path, value, *, validate=None):
    """Publish private state atomically, including durable POSIX reservation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="."+path.name+".", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if validate is not None:
            validate(tmp)
        os.replace(tmp, path)
        if os.name == "posix":
            dirfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
    finally:
        if tmp.exists():
            tmp.unlink()


def missing_resource(j):
    """Name the job's absent executable or working directory, else None."""
    exe = Path(j["argv"][0])
    if not exe.is_file() or (os.name != "nt" and not os.access(exe, os.X_OK)):
        return "EXECUTABLE_UNAVAILABLE"
    if not Path(j["cwd"]).is_dir():
        return "CWD_UNAVAILABLE"
    return None


def jobs_from(path, *, require_resources=True, resource_job=None):
    """Validate the whole registry.

    Dispatch passes require_resources=False: a path that has since disappeared
    holds only its own job, checked when that job is due.
    A scoped read may pass resource_job to check only that job's resources.
    """
    cfg = load(path, None)
    if not isinstance(cfg, dict) or cfg.get("schema_version") != 1:
        raise ValueError("invalid job registry")
    jobs = cfg["jobs"]
    if not isinstance(jobs, list):
        raise ValueError("jobs must be a list")
    seen = set()
    for j in jobs:
        ident = j["id"]
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", ident) or ident in seen:
            raise ValueError("invalid or duplicate job ID")
        seen.add(ident)
        if type(j["enabled"]) is not bool:
            raise ValueError("enabled must be boolean")
        s = j["schedule"]
        if s["type"] == "daily":
            times = s["at"] if isinstance(s["at"], list) else [s["at"]]
            if not times or len(set(times)) != len(times) or not all(
                isinstance(v,str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d",v) for v in times
            ):
                raise ValueError("invalid daily time")
        elif s["type"] == "interval":
            if type(s["minutes"]) is not int or not 3 <= s["minutes"] <= 1440:
                raise ValueError("invalid interval")
        elif s["type"] == "once":
            if set(s) != {"type"}:
                raise ValueError("once schedule has no clock parameters")
        else:
            raise ValueError("invalid schedule type")
        if not j["enabled"]:
            continue
        argv = j["argv"]
        if not isinstance(argv, list) or not argv or not all(isinstance(a,str) and a for a in argv):
            raise ValueError("enabled job needs a fixed argument list")
        exe = Path(argv[0])
        cwd = Path(j["cwd"])
        if not exe.is_absolute() or (os.name == "nt" and exe.suffix.lower() != ".exe"):
            raise ValueError("job must use an existing absolute executable path")
        if not cwd.is_absolute():
            raise ValueError("job must use an existing absolute working directory")
        if require_resources and (resource_job is None or ident == resource_job):
            missing = missing_resource(j)
            if missing == "EXECUTABLE_UNAVAILABLE":
                raise ValueError("job must use an existing absolute executable path")
            if missing:
                raise ValueError("job must use an existing absolute working directory")
        if type(j["timeout_minutes"]) is not int or not 1 <= j["timeout_minutes"] <= 50:
            raise ValueError("invalid timeout")
    return jobs

def slot_for(schedule, t):
    if schedule["type"] == "once":
        return "once"
    if schedule["type"] == "daily":
        times = schedule["at"] if isinstance(schedule["at"],list) else [schedule["at"]]
        due_list = []
        for value in times:
            h,m = map(int,value.split(":"))
            due = t.replace(hour=h,minute=m,second=0,microsecond=0)
            due_list.append(due if due<=t else due-dt.timedelta(days=1))
        return stamp(max(due_list))
    period = schedule["minutes"] * 60
    tick = int(t.timestamp()) // period * period
    return stamp(dt.datetime.fromtimestamp(tick, dt.timezone.utc))

def compare_slots(slot, previous):
    """Compare aware slot instants; malformed previous state is not new work."""
    try:
        current = dt.datetime.fromisoformat(slot)
        prior = dt.datetime.fromisoformat(previous)
        if current.utcoffset() is None or prior.utcoffset() is None:
            return None
        return (current > prior) - (current < prior)
    except (TypeError, ValueError, OverflowError):
        return None


def eligible(j, old, t):
    if j["schedule"]["type"] == "once":
        # The caller must use a fresh ID for a new admitted request. A clock
        # tick, crash, failure or force-run cannot create another attempt.
        return not old
    slot = slot_for(j["schedule"], t)
    if not old:
        return True
    order = compare_slots(slot, old.get("slot"))
    # Preserve the last observed slot across a backwards clock adjustment.
    # A manual forced run remains an explicit operator override.
    if order is None or order < 0:
        return False
    if order > 0:
        return True
    if old.get("status") in ("SUCCESS", "HOLD"):
        return False
    # A crashed RUNNING record is retryable after the same delay.
    if old.get("attempts",0) >= 3:
        return False
    try:
        return (t - dt.datetime.fromisoformat(old["started_at"])).total_seconds() >= 1800
    except (KeyError, ValueError):
        return False

def acquire(path, *, timeout=0):
    f = path.open("a+b")
    f.seek(0,2)
    if f.tell()==0:
        f.write(b"\0")
        f.flush()
    f.seek(0)
    deadline = time.monotonic() + timeout
    while True:
        try:
            if os.name == "nt":
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except OSError:
            if time.monotonic() >= deadline:
                f.close()
                return None
            time.sleep(0.01)
            f.seek(0)

def release(lock):
    lock.seek(0)
    if os.name == "nt":
        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    lock.close()


def save_job_state(state_dir, ident, entry):
    """Merge a job update with cycle state under a short-lived state lock."""
    lock = acquire(state_dir / "state.lock", timeout=5)
    if lock is None:
        raise OSError("runner state busy")
    try:
        path = state_dir / "state.json"
        current = load(path, {})
        if type(current) is not dict:
            raise ValueError("invalid runner state")
        current[ident] = entry
        save(path, current)
    finally:
        release(lock)


def execute(j):
    if os.name != "nt":
        p = subprocess.Popen(j["argv"], cwd=j["cwd"], shell=False,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            return p.wait(timeout=j["timeout_minutes"]*60)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.wait(timeout=20)
            return 124
    # Do not expose task stdout/stderr: per-job outputs belong to its owner.
    # Give console jobs a hidden console that their ordinary descendants
    # can inherit. CREATE_NO_WINDOW alone leaves descendants free to create
    # a new visible console when they launch gh/git/python.
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    p = subprocess.Popen(j["argv"], cwd=j["cwd"], shell=False,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        startupinfo=startup, creationflags=subprocess.CREATE_NEW_CONSOLE)
    try:
        return p.wait(timeout=j["timeout_minutes"]*60)
    except subprocess.TimeoutExpired:
        if p.poll() is None:
            subprocess.run(["taskkill.exe","/PID",str(p.pid),"/T","/F"],
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=20,check=False,
                creationflags=subprocess.CREATE_NO_WINDOW)
        if p.poll() is None:
            p.kill()
        p.wait(timeout=20)
        return 124

def dispatch(jobs, state_dir, *, only=None, force=False, clock=now, run=execute,
             missing=None):
    state_dir.mkdir(parents=True, exist_ok=True)
    lock = acquire(state_dir/"runner.lock")
    if lock is None:
        print("BUSY: another runner owns the lock")
        return 0
    path = state_dir/"state.json"
    try:
        state = load(path,{})
        if not isinstance(state,dict):
            raise ValueError("invalid state")
        failed = False
        for j in jobs:
            ident = j["id"]
            if only is not None and ident != only:
                continue
            if not j["enabled"]:
                if only == ident:
                    print("HOLD "+ident)
                    return 2
                continue
            t = clock()
            old = state.get(ident,{})
            if j["schedule"]["type"] == "once" and ident in state:
                # Even malformed/empty prior state is evidence of a possible
                # attempt. Never let force or elapsed time erase it.
                if only == ident and force:
                    print("HOLD "+ident+" ONE_SHOT_ALREADY_RESERVED")
                    return 2
                continue
            if not force and not eligible(j,old,t):
                continue
            absent = missing(j) if missing else None
            if absent:
                # Not reserved: the job stays runnable once the path returns.
                print("HOLD "+ident+" "+absent)
                failed = True
                continue
            slot = slot_for(j["schedule"], t)
            entry = {"slot":slot, "status":"RUNNING", "started_at":stamp(t),
                     "attempts":(old.get("attempts",0) if compare_slots(slot, old.get("slot"))==0 else 0)+1}
            state[ident] = entry
            save_job_state(state_dir, ident, entry)
            try:
                code = run(j)
            except Exception:
                code = 125
            entry.update({"status":"SUCCESS" if code==0 else "FAILED",
                "finished_at":stamp(clock()), "exit_code":code})
            save_job_state(state_dir, ident, entry)
            with (state_dir/"activity.jsonl").open("a",encoding="utf-8") as f:
                f.write(json.dumps({"job":ident,**entry},ensure_ascii=False)+"\n")
            print(ident+" "+entry["status"]+" "+str(code))
            failed |= code != 0
        return 1 if failed else 0
    finally:
        release(lock)

# The existing local launcher owns persistence; this state machine never launches
# a process or grants execution authority. Only a trusted existing launcher may
# report a verified terminal outcome. Unknown outcomes remain reserved.
_CYCLE_KEY = "_autonomy_cycles_v1"
_CYCLE_RECEIPTS_KEY = "_autonomy_comment_receipts_v1"
_CYCLE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
_CYCLE_RUN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
# Shared natural-language instructions. The worker chooses and interprets work;
# the cycle only selects which instruction is due.
_CYCLE_DICTIONARY = (
    # A headless turn starts with no memory of the last one.
    "Every turn: read AGENTS.md first unless its current text is already in this "
    "session, and apply necessity, removal, simplification and reuse (イーロン式) "
    "before building anything. "
    "LINEAR: 「続けて」「再開」「継続」「イーロン式で」. "
    "Waiting, no new request or no open PR is not a lack of work: "
    "take another unfinished item from the owning records. "
    "Continue the objective, choose the next genuine eligible work yourself, "
    "save results with the owner and move on without waiting for another request. "
    "Consult or delegate directly through existing authorized routes when useful. "
    "REASSESS: 「大局判断」「ほんとにそれ書いてんの」「ほんとにそれ必要なの」. "
    "Recheck the objective, evidence, remaining work and whether the current route "
    "is necessary. Choose continue, reroute, separate, hold or end. "
    "Apply the relevant development principles in AGENTS.md and the current "
    "Drive 03 source linked from #734. Revalidate necessity, remove unnecessary "
    "work, simplify and reuse existing mechanisms before optimizing or automating. "
    "Check relevant owner records and active work within your authority. "
    "Start from a concrete known objective and owning Issue, reusing supplied current "
    "source evidence and reading only missing applicable originals. For devflow's own "
    "autonomy objective use #1045/#1416 and the relevant implementation Owner (e.g. #541); "
    "select one unfinished part of the actual next circuit, not unrelated repo maintenance. "
    "AGENTS.md section 2 permits the known exact scoped task read even with other Issues "
    "unclassified. Do not re-bootstrap, search every Issue, or retrieve the complete "
    "work view when a known objective/Owner and relevant source already suffice. "
    "Use the owning Issue body and only its relevant recent or explicitly referenced "
    "comments through existing scoped/recent readers; do not retrieve its entire comment "
    "history or repeat unchanged workspace/inbox reads just to choose the next work. "
    "AGENTS.md section 5's broad-request classifier and coordinator Claim/ACK apply to "
    "the classified execution that requires them, not ordinary consultation, information "
    "acquisition, independent analysis or preparation. If a required Claim or ACK for "
    "an actual execution is unavailable, do not execute it; continue independently safe "
    "analysis or preparation and use the existing authorized handoff. A goal or read "
    "result is never an execution grant. "
    "No new request or incomplete discovery alone does not rule out independent work. "
    "Preserve safety, permission, cost, one-use and required CI/review boundaries."
)
_CYCLE_INSTRUCTIONS = {
    "LINEAR": "続けて。 " + _CYCLE_DICTIONARY,
    "REASSESS": "大局判断。 " + _CYCLE_DICTIONARY,
}


def cycle_transition(previous, event, *, run_id=None, generation=None, participation=None,
                     draw=None, expected_kind=None):
    """Return (state, decision) for an explicitly local, verified lifecycle event.

    BEGIN reserves one launch; it does not authorize or perform it. SUCCESS and
    FAILURE require a known terminal result from the existing launcher. An
    unknown result must not be reported as either. Mode changes never stop an
    active process. Duplicate terminal notifications do not advance the count.
    """
    def threshold():
        import secrets
        value = secrets.randbelow(6) + 3 if draw is None else draw()
        if type(value) is not int or not 3 <= value <= 8:
            raise ValueError("invalid cycle threshold")
        return value

    if event not in ("status", "mode", "begin", "success", "failure", "idle", "reassess"):
        raise ValueError("invalid cycle event")
    if expected_kind is not None and (event != "begin" or type(expected_kind) is not str
                                      or expected_kind not in _CYCLE_INSTRUCTIONS):
        raise ValueError("expected kind applies only to a begin reservation")
    if (event in ("begin", "success", "failure", "idle")) != (run_id is not None):
        raise ValueError("run id required only for lifecycle events")
    if (event in ("begin", "success", "failure", "idle")) != (generation is not None):
        raise ValueError("generation required only for lifecycle events")
    if generation is not None and (type(generation) is not int or generation < 0):
        raise ValueError("invalid cycle generation")
    if run_id is not None and (type(run_id) is not str or not _CYCLE_RUN.fullmatch(run_id)):
        raise ValueError("invalid cycle run id")
    if event == "mode":
        if participation not in ("auto", "manual", "stopped"):
            raise ValueError("invalid participation")
    elif participation is not None:
        raise ValueError("participation applies only to mode")
    if previous is None:
        if event == "status":
            return None, {"status": "UNREGISTERED"}
        if event != "mode":
            raise ValueError("cycle not registered")
        state = {"mode": "manual", "linear_completed": 0, "threshold": threshold(),
                 "reassess": False, "generation": 0, "active": None, "last": None}
    else:
        if (type(previous) is not dict
                or set(previous) != {"mode", "linear_completed", "threshold", "reassess", "generation", "active", "last"}
                or previous["mode"] not in ("auto", "manual", "stopped")
                or type(previous["linear_completed"]) is not int
                or not 0 <= previous["linear_completed"] <= 8
                or type(previous["threshold"]) is not int
                or not 3 <= previous["threshold"] <= 8
                or type(previous["generation"]) is not int or previous["generation"] < 0
                or type(previous["reassess"]) is not bool):
            raise ValueError("invalid stored cycle")
        for field in ("active", "last"):
            item = previous[field]
            if item is not None and (
                type(item) is not dict or set(item) != {"run_id", "kind", "outcome", "generation"}
                or type(item["run_id"]) is not str or not _CYCLE_RUN.fullmatch(item["run_id"])
                or type(item["generation"]) is not int or not 1 <= item["generation"] <= previous["generation"]
                or item["kind"] not in _CYCLE_INSTRUCTIONS
                or item["outcome"] not in (("RUNNING",) if field == "active" else ("SUCCESS", "FAILURE", "IDLE"))
            ):
                raise ValueError("invalid stored cycle run")
        state = dict(previous)
    kind = ("REASSESS" if state["reassess"] or
            state["linear_completed"] >= state["threshold"] else "LINEAR")
    if event == "status":
        return state, {"status": "OBSERVED", "next_kind": kind}
    if event == "mode":
        if previous is not None and state["mode"] != participation:
            # Invalidate pending begin requests without cancelling an active run.
            state["generation"] += 1
        state["mode"] = participation
        return state, {"status": "MODE_SET", "next_kind": kind}
    if event == "reassess":
        state["reassess"] = True
        return state, {"status": "REASSESS_REQUESTED", "next_kind": "REASSESS"}
    active, last = state["active"], state["last"]
    if event == "begin":
        if generation != state["generation"]:
            return state, {"status": "STALE"}
        if active is not None:
            return state, {"status": "BUSY"}
        if last is not None and last["run_id"] == run_id:
            return state, {"status": "DUPLICATE"}
        if state["mode"] != "auto":
            return state, {"status": "PAUSED"}
        if expected_kind is not None and kind != expected_kind:
            return state, {"status": "KIND_CHANGED", "next_kind": kind}
        state["generation"] += 1
        if kind == "REASSESS":
            # Consume only the request observed at start. New requests remain
            # pending even if they arrive while this review is running.
            state["reassess"] = False
        state["active"] = {"run_id": run_id, "kind": kind, "outcome": "RUNNING",
                           "generation": state["generation"]}
        return state, {"status": "RESERVED", "kind": kind, "instruction": _CYCLE_INSTRUCTIONS[kind]}
    outcome = {"success": "SUCCESS", "failure": "FAILURE", "idle": "IDLE"}[event]
    if last is not None and last["run_id"] == run_id and last["generation"] == generation:
        if last["outcome"] != outcome:
            raise ValueError("conflicting terminal result")
        return state, {"status": "DUPLICATE"}
    if active is None or active["run_id"] != run_id or active["generation"] != generation:
        raise ValueError("terminal result does not match active run")
    if outcome == "FAILURE":
        state["reassess"] = True
    elif outcome == "IDLE":
        # An unfinished reassessment remains due; idle discovery is not progress.
        if active["kind"] == "REASSESS":
            state["reassess"] = True
    elif active["kind"] == "REASSESS":
        state.update(linear_completed=0, threshold=threshold())
    else:
        state["linear_completed"] += 1
    state["last"] = {**active, "outcome": outcome}
    state["active"] = None
    return state, {"status": "RECORDED"}


def validate_cycle_instance(instance):
    """Validate a cycle name before using it in a state key or lock path."""
    if type(instance) is not str or not _CYCLE_ID.fullmatch(instance):
        raise ValueError("invalid cycle instance")


def cycle_command(state_dir, instance, event, *, run_id=None, generation=None, participation=None, receipt=None,
                  reassess_on_success=False, lock_timeout=0, expected_kind=None):
    """Persist a verified lifecycle event and optional GitHub comment receipt.

    The trusted adapter must verify the source and terminal independently, e.g.
    EC verified_terminal. This function does not authenticate comments.
    Receipt consumption and the cycle update share the existing state lock/save.
    """
    if type(reassess_on_success) is not bool or (reassess_on_success and event != "success"):
        raise ValueError("reassessment applies only to a verified success")
    if receipt is not None and (
        event not in ("success", "failure", "idle") or type(receipt) is not tuple or len(receipt) != 2
        or any(type(value) is not int for value in receipt)
        or not 0 < receipt[0] < receipt[1] <= 2**63 - 1
    ):
        raise ValueError("invalid cycle receipt")
    validate_cycle_instance(instance)
    lock = acquire(state_dir / "state.lock", timeout=lock_timeout)
    if lock is None:
        return {"status": "BUSY"}
    try:
        path = state_dir / "state.json"
        all_state = load(path, {})
        if type(all_state) is not dict or type(all_state.get(_CYCLE_KEY, {})) is not dict:
            raise ValueError("invalid runner state")
        cycles = dict(all_state.get(_CYCLE_KEY, {}))
        previous = cycles.get(instance)
        if instance in cycles and previous is None:
            raise ValueError("invalid stored cycle")
        if receipt is not None:
            # Check durable receipt identity before applying a lifecycle event.
            # An older replay need not match the current active/last run.
            if (previous is None or type(run_id) is not str or not _CYCLE_RUN.fullmatch(run_id)
                    or type(generation) is not int or generation < 0 or participation is not None):
                raise ValueError("invalid receipt lifecycle event")
            cycle_transition(previous, "status")
            receipts = all_state.get(_CYCLE_RECEIPTS_KEY, {})
            if type(receipts) is not dict:
                raise ValueError("invalid stored cycle receipts")
            terminals = set()
            for key, value in receipts.items():
                if type(key) is not str or not re.fullmatch(r"[1-9][0-9]{0,18}", key):
                    raise ValueError("invalid stored cycle receipt source")
                if type(value) is dict:
                    if (set(value) != {"terminal_comment_id", "event", "instance", "run_id", "generation"}
                            or value["event"] not in ("failure", "idle")
                            or type(value["instance"]) is not str or not _CYCLE_ID.fullmatch(value["instance"])
                            or type(value["run_id"]) is not str or not _CYCLE_RUN.fullmatch(value["run_id"])
                            or type(value["generation"]) is not int or value["generation"] < 1):
                        raise ValueError("invalid stored cycle receipt identity")
                    value = value["terminal_comment_id"]
                if type(value) is not int or not int(key) < value <= 2**63 - 1 or value in terminals:
                    raise ValueError("invalid stored cycle receipt terminal")
                terminals.add(value)
            source, terminal = receipt
            # Preserve legacy success entries. Non-success receipts carry their
            # exact lifecycle identity and cannot be reinterpreted as success.
            entry = terminal if event == "success" else {
                "terminal_comment_id": terminal, "event": event, "instance": instance,
                "run_id": run_id, "generation": generation,
            }
            prior = receipts.get(str(source))
            if prior is not None:
                if prior != entry:
                    raise ValueError("conflicting cycle receipt")
                return {"status": "DUPLICATE_RECEIPT", "state": previous}
            if terminal in terminals:
                raise ValueError("terminal already bound to another source")
        state, decision = cycle_transition(previous, event, run_id=run_id, generation=generation,
                                           participation=participation, expected_kind=expected_kind)
        if (reassess_on_success and decision["status"] == "RECORDED"
                and state["last"]["kind"] == "LINEAR"):
            # Saved with the terminal result, so contention cannot drop it.
            # A refused reassessment does not queue another one.
            state = {**state, "reassess": True}
        if receipt is not None:
            if decision["status"] != "RECORDED":
                raise ValueError("receipt does not match a new terminal result")
            all_state[_CYCLE_RECEIPTS_KEY] = {**receipts, str(source): entry}
        if state != previous:
            cycles[instance] = state
            all_state[_CYCLE_KEY] = cycles
            save(path, all_state)
        return {**decision, "state": state}
    finally:
        lock.seek(0)
        if os.name == "nt":
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode",choices=["tick","status","run","check","cycle"])
    p.add_argument("--job")
    p.add_argument("--instance")
    p.add_argument("--event", choices=["status","mode","begin","success","failure","idle","reassess"])
    p.add_argument("--run-id")
    p.add_argument("--generation", type=int)
    p.add_argument("--source-comment-id", type=int)
    p.add_argument("--terminal-comment-id", type=int)
    p.add_argument("--participation", choices=["auto","manual","stopped"])
    p.add_argument("--state-dir", type=Path, help="Existing absolute operator-owned directory containing jobs.json and runtime state")
    args=p.parse_args(argv)
    state_dir=args.state_dir
    if state_dir is None:
        # Preserve the original standalone runner.py CLI, not implicit
        # mutable state in the new tracked tools/local_autorunner.py.
        if Path(__file__).name != "runner.py":
            p.error("--state-dir is required for the common entry")
        state_dir=ROOT
    if not state_dir.is_absolute() or not state_dir.is_dir():
        p.error("--state-dir must be an existing absolute directory")
    state_dir=state_dir.resolve()
    if any((parent/".git").exists() for parent in (state_dir, *state_dir.parents)):
        p.error("local jobs and state must be outside Git worktrees")
    # Recover existing lifecycle evidence independently of unrelated job definitions.
    # Stopping or pausing a registered instance must not depend on them either.
    narrowing = args.event == "mode" and args.participation in ("manual", "stopped")
    recover_cycle = (args.mode == "cycle"
                     and (narrowing or args.event in ("status", "success", "failure", "idle"))
                     and (state_dir / "state.json").is_file()
                     and (state_dir / "state.lock").is_file())
    if recover_cycle and narrowing:
        # Only an instance already registered; never create one here.
        all_state = load(state_dir / "state.json", {})
        cycles = all_state.get(_CYCLE_KEY) if type(all_state) is dict else None
        recover_cycle = type(cycles) is dict and args.instance in cycles
    if not recover_cycle:
        jobs=jobs_from(state_dir/"jobs.json", require_resources=args.mode=="check")
    if args.mode == "cycle":
        if args.job or not args.instance or not args.event:
            p.error("cycle requires --instance and --event; --job is not supported")
        if (args.source_comment_id is None) != (args.terminal_comment_id is None):
            p.error("both comment IDs are required for a receipt")
        receipt = (None if args.source_comment_id is None else
                   (args.source_comment_id, args.terminal_comment_id))
        result = cycle_command(state_dir, args.instance, args.event,
                               run_id=args.run_id, generation=args.generation,
                               participation=args.participation, receipt=receipt)
        print(json.dumps(result, ensure_ascii=False))
        return 2 if result["status"] == "BUSY" else 0
    if any(x is not None for x in (args.instance, args.event, args.run_id, args.generation, args.participation, args.source_comment_id, args.terminal_comment_id)):
        p.error("cycle options apply only to cycle")
    if args.mode=="check":
        print("VALID registry:",len(jobs),"jobs")
        return 0
    if args.mode=="status":
        state=load(state_dir/"state.json",{})
        for j in jobs:
            print(j["id"],"ENABLED" if j["enabled"] else "HOLD",json.dumps(state.get(j["id"],{})))
        return 0
    if args.mode=="run":
        if args.job not in {j["id"] for j in jobs}:
            p.error("unknown job")
        return dispatch(jobs,state_dir,only=args.job,force=True,missing=missing_resource)
    if args.job:
        p.error("--job applies only to run")
    return dispatch(jobs,state_dir,missing=missing_resource)

if __name__=="__main__":
    try:
        raise SystemExit(main())
    except (ValueError,KeyError,OSError,TypeError):
        print("Runner configuration/state error; no unvalidated command launched.")
        raise SystemExit(3)
