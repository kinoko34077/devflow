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


def jobs_from(path):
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
            if type(s["minutes"]) is not int or not 5 <= s["minutes"] <= 1440:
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
        if not exe.is_absolute() or not exe.is_file() or (exe.suffix.lower() != ".exe" if os.name == "nt" else not os.access(exe, os.X_OK)):
            raise ValueError("job must use an existing absolute executable path")
        if not cwd.is_absolute() or not cwd.is_dir():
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

def acquire(path):
    f = path.open("a+b")
    f.seek(0,2)
    if f.tell()==0:
        f.write(b"\0")
        f.flush()
    f.seek(0)
    try:
        if os.name == "nt":
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f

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

def dispatch(jobs, state_dir, *, only=None, force=False, clock=now, run=execute):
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
            slot = slot_for(j["schedule"], t)
            entry = {"slot":slot, "status":"RUNNING", "started_at":stamp(t),
                     "attempts":(old.get("attempts",0) if compare_slots(slot, old.get("slot"))==0 else 0)+1}
            state[ident] = entry
            save(path,state)
            try:
                code = run(j)
            except Exception:
                code = 125
            entry.update({"status":"SUCCESS" if code==0 else "FAILED",
                "finished_at":stamp(clock()), "exit_code":code})
            save(path,state)
            with (state_dir/"activity.jsonl").open("a",encoding="utf-8") as f:
                f.write(json.dumps({"job":ident,**entry},ensure_ascii=False)+"\n")
            print(ident+" "+entry["status"]+" "+str(code))
            failed |= code != 0
        return 1 if failed else 0
    finally:
        lock.seek(0)
        if os.name == "nt":
            msvcrt.locking(lock.fileno(),msvcrt.LK_UNLCK,1)
        else:
            fcntl.flock(lock.fileno(),fcntl.LOCK_UN)
        lock.close()

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode",choices=["tick","status","run","check"])
    p.add_argument("--job")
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
    jobs=jobs_from(state_dir/"jobs.json")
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
        return dispatch(jobs,state_dir,only=args.job,force=True)
    if args.job:
        p.error("--job applies only to run")
    return dispatch(jobs,state_dir)

if __name__=="__main__":
    try:
        raise SystemExit(main())
    except (ValueError,KeyError,OSError,TypeError):
        print("Runner configuration/state error; no unvalidated command launched.")
        raise SystemExit(3)
