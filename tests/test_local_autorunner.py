import datetime as dt
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from tools import local_autorunner as runner

T = dt.datetime(2026, 11, 24, 10, 37, tzinfo=dt.timezone(dt.timedelta(hours=9)))
def job(ident, enabled=True):
    return {"id":ident,"enabled":enabled,"schedule":{"type":"daily","at":"04:00"}}
class RunnerTests(unittest.TestCase):
    def test_daily_slots_and_midnight(self):
        self.assertEqual(runner.slot_for({"type":"daily","at":"04:00"},T),"2026-11-24T04:00:00+09:00")
        self.assertEqual(runner.slot_for({"type":"daily","at":"04:00"},T.replace(hour=3)),"2026-11-23T04:00:00+09:00")
        self.assertEqual(runner.slot_for({"type":"daily","at":["00:47","12:47"]},T),"2026-11-24T00:47:00+09:00")
    def test_success_skips_and_fail_independent(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            seen=[]
            def run(j):
                seen.append(j["id"])
                return 1 if j["id"]=="a" else 0
            jobs=[job("a"),job("b"),job("held",False)]
            self.assertEqual(runner.dispatch(jobs,root,clock=lambda:T,run=run),1)
            self.assertEqual(seen,["a","b"])
            self.assertEqual(runner.dispatch(jobs,root,clock=lambda:T+dt.timedelta(minutes=5),run=run),0)
            self.assertEqual(seen,["a","b"])
            self.assertEqual(runner.dispatch(jobs,root,clock=lambda:T+dt.timedelta(minutes=31),run=run),1)
            self.assertEqual(seen,["a","b","a"])
            self.assertEqual(runner.dispatch(jobs,root,only="held",force=True,clock=lambda:T,run=run),2)
            self.assertEqual(seen,["a","b","a"])
    def test_lock_rejects_overlap(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            lock=runner.acquire(root/"runner.lock")
            try:
                called=[]
                self.assertEqual(runner.dispatch([job("a")],root,clock=lambda:T,run=lambda j:called.append(j)),0)
                self.assertEqual(called,[])
            finally:
                lock.close()
    def test_unknown_schedule_and_enabled_empty_command_rejected(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            p=root/"jobs.json"
            j=job("a")
            j["argv"]=[]
            runner.save(p,{"schema_version":1,"jobs":[j]})
            with self.assertRaises(ValueError):
                runner.jobs_from(p)
    def test_three_attempt_limit_new_slot(self):
        j=job("a")
        old={"slot":runner.slot_for(j["schedule"],T),"status":"FAILED","attempts":3,"started_at":runner.stamp(T)}
        self.assertFalse(runner.eligible(j,old,T+dt.timedelta(hours=1)))
        self.assertTrue(runner.eligible(j,old,T+dt.timedelta(days=1)))
    def test_backward_clock_preserves_last_slot_and_resumes_next_slot(self):
        for schedule, step in (
                ({"type":"interval","minutes":60}, dt.timedelta(hours=1)),
                ({"type":"daily","at":"04:00"}, dt.timedelta(days=1))):
            with self.subTest(schedule=schedule), TemporaryDirectory() as d:
                root=Path(d)
                j={"id":"a","enabled":True,"schedule":schedule}
                seen=[]
                def run(job):
                    seen.append(job["id"])
                    return 0
                self.assertEqual(runner.dispatch([j],root,clock=lambda:T,run=run),0)
                before=(root/"state.json").read_bytes()
                for at in (T-step, T, T-step):
                    self.assertEqual(runner.dispatch([j],root,clock=lambda:at,run=run),0)
                    self.assertEqual(before,(root/"state.json").read_bytes())
                self.assertEqual(seen,["a"])
                self.assertEqual(runner.dispatch([j],root,clock=lambda:T+step,run=run),0)
                self.assertEqual(seen,["a","a"])
                self.assertEqual(len((root/"activity.jsonl").read_text().splitlines()),2)

    def test_equivalent_slot_offset_preserves_retry_count(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            j={"id":"a","enabled":True,"schedule":{"type":"interval","minutes":60}}
            at=T.replace(minute=5)
            slot=dt.datetime.fromisoformat(runner.slot_for(j["schedule"],at))
            old={"slot":slot.astimezone(dt.timezone(dt.timedelta(hours=9))).isoformat(),
                 "status":"FAILED","attempts":2,"started_at":runner.stamp(at)}
            runner.save(root/"state.json",{"a":old})
            self.assertFalse(runner.eligible(j,old,at+dt.timedelta(minutes=5)))
            self.assertTrue(runner.eligible(j,old,at+dt.timedelta(minutes=31)))
            self.assertEqual(runner.dispatch([j],root,clock=lambda:at+dt.timedelta(minutes=31),run=lambda _:1),1)
            state=runner.load(root/"state.json",{})["a"]
            self.assertEqual(state["attempts"],3)
            self.assertFalse(runner.eligible(j,state,at+dt.timedelta(minutes=32)))

    def test_invalid_or_future_previous_slot_is_not_new_work(self):
        j=job("a")
        for previous in (None,"invalid","2026-11-23T04:00:00", "2026-11-25T04:00:00+09:00"):
            with self.subTest(previous=previous):
                self.assertFalse(runner.eligible(j,{"slot":previous,"status":"SUCCESS"},T))
        self.assertTrue(runner.eligible(j,{},T))

    def test_three_minute_interval_registry_and_slots(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            path = root / "jobs.json"
            j = {"id": "periodic", "enabled": True,
                 "schedule": {"type": "interval", "minutes": 3},
                 "argv": [sys.executable], "cwd": str(root),
                 "timeout_minutes": 1}
            runner.save(path, {"schema_version": 1, "jobs": [j]})
            self.assertEqual(runner.jobs_from(path), [j])
            seen = []
            def run(job):
                seen.append(job["id"])
                return 0
            for at in (T, T + dt.timedelta(seconds=1), T + dt.timedelta(minutes=3)):
                self.assertEqual(runner.dispatch([j], root, clock=lambda: at, run=run), 0)
            self.assertEqual(seen, ["periodic", "periodic"])
            j["schedule"]["minutes"] = 2
            runner.save(path, {"schema_version": 1, "jobs": [j]})
            with self.assertRaises(ValueError):
                runner.jobs_from(path)

    def test_interval_slot(self):
        self.assertEqual(runner.slot_for({"type":"interval","minutes":60},T),"2026-11-24T01:00:00+00:00")

    @unittest.skipUnless(os.name == "nt", "Windows console only")
    def test_console_job_and_grandchild_not_visible(self):
        import sys
        import subprocess
        console_python = str(Path(sys.executable).with_name("python.exe"))
        probe = ("import ctypes; "
                 "ctypes.windll.kernel32.GetConsoleWindow.restype=ctypes.c_void_p; "
                 "ctypes.windll.user32.IsWindowVisible.argtypes=[ctypes.c_void_p]; "
                 "h=ctypes.windll.kernel32.GetConsoleWindow(); "
                 "assert not h or not ctypes.windll.user32.IsWindowVisible(h), 'visible console'")
        nested = probe + "; import subprocess; subprocess.check_call([" + repr(console_python) + ", '-c', " + repr(probe) + "])"
        j = {"argv":[console_python,"-c",nested],"cwd":str(Path(__file__).parent),"timeout_minutes":1}
        self.assertEqual(runner.execute(j),0)

    def test_once_never_repeats_after_success_failure_or_restart(self):
        for code in (0, 1, 2, 124):
            with self.subTest(code=code), TemporaryDirectory() as d:
                root=Path(d)
                j={"id":"request-a","enabled":True,"schedule":{"type":"once"}}
                seen=[]
                def run(job):
                    seen.append(job["id"])
                    return code
                self.assertEqual(runner.dispatch([j],root,clock=lambda:T,run=run),int(code!=0))
                before=(root/"state.json").read_bytes()
                for at in (T, T+dt.timedelta(minutes=5), T+dt.timedelta(days=2), T-dt.timedelta(days=2)):
                    self.assertEqual(runner.dispatch([j],root,clock=lambda:at,run=run),0)
                    self.assertEqual((root/"state.json").read_bytes(),before)
                self.assertEqual(runner.dispatch([j],root,only=j["id"],force=True,clock=lambda:T,run=run),2)
                self.assertEqual(seen,["request-a"])
                self.assertEqual(len((root/"activity.jsonl").read_text().splitlines()),1)
                # A separately admitted request may use the same fixed recipe.
                k={**j,"id":"request-b"}
                self.assertEqual(runner.dispatch([j,k],root,clock=lambda:T,run=run),int(code!=0))
                self.assertEqual(seen,["request-a","request-b"])

    def test_once_uncertain_or_malformed_existing_state_blocks(self):
        for old in ({},None,{"slot":"once","status":"RUNNING","attempts":1},
                    {"slot":"invalid","status":"UNKNOWN"}):
            with self.subTest(old=old), TemporaryDirectory() as d:
                root=Path(d)
                j={"id":"a","enabled":True,"schedule":{"type":"once"}}
                runner.save(root/"state.json",{"a":old})
                before=(root/"state.json").read_bytes()
                seen=[]
                self.assertEqual(runner.dispatch([j],root,clock=lambda:T+dt.timedelta(days=2),run=lambda j:seen.append(j)),0)
                self.assertEqual(runner.dispatch([j],root,only="a",force=True,clock=lambda:T,run=lambda j:seen.append(j)),2)
                self.assertEqual(seen,[])
                self.assertEqual((root/"state.json").read_bytes(),before)

    def test_once_rejects_clock_parameters(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            j={"id":"a","enabled":False,"schedule":{"type":"once","minutes":30}}
            runner.save(root/"jobs.json",{"schema_version":1,"jobs":[j]})
            with self.assertRaisesRegex(ValueError,"once schedule"):
                runner.jobs_from(root/"jobs.json")

if __name__=="__main__":
    unittest.main()
