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
    def test_cycle_state_lock_wait_is_opt_in(self):
        import threading
        with TemporaryDirectory() as d:
            root = Path(d)
            lock = runner.acquire(root / "state.lock")
            self.assertIsNotNone(lock)
            self.assertEqual(runner.cycle_command(root, "claude", "status")["status"], "BUSY")
            release = threading.Timer(0.05, runner.release, args=(lock,))
            release.start()
            try:
                self.assertEqual(runner.cycle_command(root, "claude", "status",
                                                      lock_timeout=2)["status"], "UNREGISTERED")
            finally:
                release.join()


    def test_cycle_returns_shared_natural_language_instructions(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            runner.cycle_command(root, "claude-main", "mode", participation="auto")
            for index, kind in enumerate(("LINEAR", "REASSESS")):
                observed = runner.cycle_command(root, "claude-main", "status")
                run_id = "dictionary-" + str(index)
                reserved = runner.cycle_command(
                    root, "claude-main", "begin", run_id=run_id,
                    generation=observed["state"]["generation"])
                self.assertEqual(reserved["kind"], kind)
                instruction = reserved["instruction"]
                for required in ("Every turn: read AGENTS.md first", "続けて", "再開", "継続", "イーロン式で", "大局判断",
                                 "ほんとにそれ書いてんの", "ほんとにそれ必要なの",
                                 "AGENTS.md", "Drive 03", "necessity",
                                 "independent work", "required CI/review",
                                 "#1045/#1416", "#541", "known exact scoped task read",
                                 "Do not re-bootstrap, search every Issue",
                                 "existing scoped/recent readers", "repeat unchanged workspace/inbox",
                                 "broad-request classifier", "not ordinary consultation",
                                 "A goal or read result is never an execution grant"):
                    self.assertIn(required, instruction)
                runner.cycle_command(root, "claude-main", "success",
                                     run_id=run_id, generation=reserved["state"]["active"]["generation"])
                runner.cycle_command(root, "claude-main", "reassess")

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

    def test_missing_path_holds_only_its_own_job_through_the_real_cli(self):
        import subprocess
        with TemporaryDirectory() as td:
            root = Path(td)
            healthy = {"id": "healthy", "enabled": True, "timeout_minutes": 1,
                       "schedule": {"type": "interval", "minutes": 3},
                       "argv": [sys.executable, "-c", "pass"], "cwd": str(root)}
            gone = dict(healthy, id="gone", cwd=str(root/"removed"))
            done = dict(gone, id="done", schedule={"type": "once"})
            runner.save(root/"jobs.json", {"schema_version": 1, "jobs": [done, gone, healthy]})
            runner.save(root/"state.json", {"done": {"status": "SUCCESS"}})
            result = subprocess.run(
                [sys.executable, "-B", "-m", "tools.local_autorunner", "tick", "--state-dir", td],
                cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 1)
            self.assertIn("HOLD gone CWD_UNAVAILABLE", result.stdout)
            self.assertNotIn("done", result.stdout)
            state = runner.load(root/"state.json", {})
            self.assertEqual(state["healthy"]["status"], "SUCCESS")
            self.assertNotIn("gone", state)
            with self.assertRaises(ValueError):
                runner.jobs_from(root/"jobs.json")

class AutonomyCycleTests(unittest.TestCase):
    def test_verified_comment_receipt_consumed_once_across_instances_and_restart(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            for instance in ("deepseek", "other"):
                runner.cycle_command(root, instance, "mode", participation="auto")
            first = runner.cycle_command(root, "deepseek", "begin", run_id="one", generation=0)
            gen = first["state"]["active"]["generation"]
            done = runner.cycle_command(root, "deepseek", "success", run_id="one",
                                        generation=gen, receipt=(101, 201))
            self.assertEqual(done["state"]["linear_completed"], 1)
            second = runner.cycle_command(root, "other", "begin", run_id="two", generation=0)
            gen2 = second["state"]["active"]["generation"]
            before = (root/"state.json").read_bytes()
            duplicate = runner.cycle_command(root, "other", "success", run_id="two",
                                             generation=gen2, receipt=(101, 201))
            self.assertEqual(duplicate["status"], "DUPLICATE_RECEIPT")
            self.assertEqual((root/"state.json").read_bytes(), before)
            with self.assertRaises(ValueError):
                runner.cycle_command(root, "other", "success", run_id="two",
                                     generation=gen2, receipt=(101, 202))
            with self.assertRaises(ValueError):
                runner.cycle_command(root, "other", "success", run_id="two",
                                     generation=gen2, receipt=(102, 201))
            with self.assertRaises(ValueError):
                runner.cycle_command(root, "other", "failure", run_id="two",
                                     generation=gen2, receipt=(101, 201))
            with self.assertRaises(ValueError):
                runner.cycle_command(root, "other", "success", run_id="two",
                                     generation=gen2, receipt=(202, 102))
            result = runner.cycle_command(root, "other", "success", run_id="two",
                                          generation=gen2, receipt=(102, 202))
            self.assertEqual(result["state"]["linear_completed"], 1)
            saved = (root/"state.json").read_bytes()
            replay = runner.cycle_command(root, "deepseek", "success", run_id="one",
                                          generation=gen, receipt=(101, 201))
            self.assertEqual(replay["status"], "DUPLICATE_RECEIPT")
            self.assertEqual((root/"state.json").read_bytes(), saved)

    def test_verified_nonsuccess_receipts_bind_outcome_and_exact_run_once(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            for instance in ("deepseek", "other"):
                runner.cycle_command(root, instance, "mode", participation="auto")
            self.command(root, "deepseek", "begin", run_id="success-one")
            self.command(root, "deepseek", "success", run_id="success-one", receipt=(101, 201))
            first = self.command(root, "deepseek", "begin", run_id="failure-one")
            gen = first["state"]["active"]["generation"]
            failed = runner.cycle_command(root, "deepseek", "failure", run_id="failure-one",
                                          generation=gen, receipt=(102, 202))
            self.assertEqual(failed["status"], "RECORDED")
            self.assertEqual(failed["state"]["linear_completed"], 1)
            self.assertTrue(failed["state"]["reassess"])
            self.assertIsNone(failed["state"]["active"])
            self.assertEqual(failed["state"]["last"]["outcome"], "FAILURE")
            self.assertEqual(runner.load(root/"state.json", {})[runner._CYCLE_RECEIPTS_KEY], {
                "101": 201, "102": {"terminal_comment_id": 202, "event": "failure",
                                    "instance": "deepseek", "run_id": "failure-one", "generation": gen}})
            next_run = self.command(root, "deepseek", "begin", run_id="idle-one")
            next_gen = next_run["state"]["active"]["generation"]
            idle = runner.cycle_command(root, "deepseek", "idle", run_id="idle-one",
                                        generation=next_gen, receipt=(103, 203))
            self.assertEqual(idle["status"], "RECORDED")
            self.assertEqual(idle["state"]["linear_completed"], 1)
            self.assertTrue(idle["state"]["reassess"])
            self.assertIsNone(idle["state"]["active"])
            self.command(root, "other", "begin", run_id="other-one")
            before = (root/"state.json").read_bytes()
            self.assertEqual(runner.cycle_command(root, "deepseek", "failure",
                              run_id="failure-one", generation=gen, receipt=(102, 202))["status"],
                             "DUPLICATE_RECEIPT")
            self.assertEqual(runner.cycle_command(root, "deepseek", "idle",
                              run_id="idle-one", generation=next_gen, receipt=(103, 203))["status"],
                             "DUPLICATE_RECEIPT")
            for instance, event, run_id, generation, receipt in (
                ("deepseek", "success", "failure-one", gen, (102, 202)),
                ("deepseek", "idle", "failure-one", gen, (102, 202)),
                ("deepseek", "failure", "other-run", gen, (102, 202)),
                ("deepseek", "failure", "failure-one", gen+1, (102, 202)),
                ("other", "failure", "failure-one", gen, (102, 202)),
                ("deepseek", "failure", "failure-one", gen, (102, 204)),
                ("other", "idle", "other-one", 1, (104, 202)),
                ("deepseek", "failure", "failure-one", gen, (101, 201)),
                ("other", "failure", "other-one", 99, (104, 204)),
            ):
                with self.subTest(instance=instance, event=event, run_id=run_id, receipt=receipt):
                    with self.assertRaises(ValueError):
                        runner.cycle_command(root, instance, event, run_id=run_id,
                                             generation=generation, receipt=receipt)
                    self.assertEqual((root/"state.json").read_bytes(), before)
            self.command(root, "other", "success", run_id="other-one", receipt=(104, 204))

    def test_malformed_nonsuccess_receipt_ledger_fails_closed(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            self.command(root, "deepseek", "mode", participation="auto")
            self.command(root, "deepseek", "begin", run_id="one")
            state = runner.load(root/"state.json", {})
            state[runner._CYCLE_RECEIPTS_KEY] = {"101": {
                "terminal_comment_id": 201, "event": "success", "instance": "deepseek",
                "run_id": "prior", "generation": 1}}
            runner.save(root/"state.json", state)
            before = (root/"state.json").read_bytes()
            with self.assertRaises(ValueError):
                self.command(root, "deepseek", "failure", run_id="one", receipt=(102, 202))
            self.assertEqual((root/"state.json").read_bytes(), before)

    def test_receipt_cli_requires_both_ids_and_persists(self):
        import subprocess
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            runner.save(root/"jobs.json", {"schema_version": 1, "jobs": []})
            def invoke(event, *args):
                return subprocess.run(
                    [sys.executable, str(Path(runner.__file__).resolve()), "cycle",
                     "--state-dir", str(root), "--instance", "deepseek", "--event", event, *args],
                    capture_output=True, text=True, timeout=10)
            self.assertEqual(invoke("mode", "--participation", "auto").returncode, 0)
            self.assertEqual(invoke("begin", "--run-id", "one", "--generation", "0").returncode, 0)
            args = ("--run-id", "one", "--generation", "1", "--source-comment-id", "101")
            self.assertNotEqual(invoke("success", *args).returncode, 0)
            result = invoke("success", *args, "--terminal-comment-id", "201")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["status"], "RECORDED")
            self.assertEqual(runner.load(root/"state.json", {})[runner._CYCLE_RECEIPTS_KEY], {"101": 201})
            self.assertEqual(invoke("begin", "--run-id", "two", "--generation", "1").returncode, 0)
            args = ("--run-id", "two", "--generation", "2", "--source-comment-id", "102")
            self.assertNotEqual(invoke("failure", *args).returncode, 0)
            result = invoke("failure", *args, "--terminal-comment-id", "202")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["state"]["linear_completed"], 1)
            self.assertEqual(invoke("begin", "--run-id", "three", "--generation", "2").returncode, 0)
            args = ("--run-id", "three", "--generation", "3", "--source-comment-id", "103",
                    "--terminal-comment-id", "203")
            result = invoke("idle", *args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["state"]["linear_completed"], 1)
            replay = invoke("idle", *args)
            self.assertEqual(replay.returncode, 0, replay.stderr)
            self.assertEqual(json.loads(replay.stdout)["status"], "DUPLICATE_RECEIPT")

    def transition(self, state, event, **kwargs):
        if event in ("begin", "success", "failure"):
            kwargs["generation"] = (
                state["generation"] if event == "begin" else
                next((item["generation"] for item in (state["active"], state["last"])
                      if item and item["run_id"] == kwargs["run_id"]), state["generation"])
            )
        return runner.cycle_transition(state, event, **kwargs)

    def command(self, root, instance, event, **kwargs):
        if event in ("begin", "success", "failure"):
            state = runner.cycle_command(root, instance, "status")["state"]
            if event == "begin":
                kwargs["generation"] = state["generation"]
            else:
                kwargs["generation"] = next(
                    (item["generation"] for item in (state["active"], state["last"])
                     if item and item["run_id"] == kwargs["run_id"]), state["generation"])
        return runner.cycle_command(root, instance, event, **kwargs)

    def test_cycle_mode_can_change_during_a_running_job(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            self.command(root, "claude", "mode", participation="auto")
            def run(job):
                self.command(root, "claude", "mode", participation="manual")
                return 0
            self.assertEqual(runner.dispatch([job("existing")], root, clock=lambda: T, run=run), 0)
            saved = runner.load(root/"state.json", {})
            self.assertEqual(saved["existing"]["status"], "SUCCESS")
            self.assertEqual(self.command(root, "claude", "status")["state"]["mode"], "manual")

    def test_real_cli_persists_cycle_and_does_not_launch(self):
        import subprocess
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            runner.save(root/"jobs.json", {"schema_version": 1, "jobs": []})
            def invoke(event, *args):
                result = subprocess.run(
                    [sys.executable, str(Path(runner.__file__).resolve()), "cycle",
                     "--state-dir", str(root), "--instance", "claude", "--event", event, *args],
                    capture_output=True, text=True, check=True, timeout=10)
                return json.loads(result.stdout)
            invoke("mode", "--participation", "auto")
            start = invoke("begin", "--run-id", "session-1", "--generation", "0")
            self.assertEqual(start["kind"], "LINEAR")
            invoke("success", "--run-id", "session-1", "--generation", "1")
            self.assertEqual(invoke("status")["state"]["linear_completed"], 1)
            self.assertFalse((root/"activity.jsonl").exists())

    def test_cycle_cli_recovers_registered_state_with_unusable_registry(self):
        import subprocess
        for damaged in ("missing", "malformed"):
            with self.subTest(registry=damaged), TemporaryDirectory() as td:
                root = Path(td).resolve()
                registry = root / "jobs.json"
                runner.save(registry, {"schema_version": 1, "jobs": []})

                def invoke(event, *args, instance="claude"):
                    return subprocess.run(
                        [sys.executable, str(Path(runner.__file__).resolve()), "cycle",
                         "--state-dir", str(root), "--instance", instance,
                         "--event", event, *args],
                        capture_output=True, text=True, timeout=10)

                self.assertEqual(invoke("mode", "--participation", "auto").returncode, 0)
                start = invoke("begin", "--run-id", "one", "--generation", "0")
                self.assertEqual(start.returncode, 0, start.stderr)
                generation = str(json.loads(start.stdout)["state"]["active"]["generation"])
                if damaged == "missing":
                    registry.unlink()
                else:
                    registry.write_text("{broken", encoding="utf-8")
                before = (root / "state.json").read_bytes()
                observed = invoke("status")
                self.assertEqual(observed.returncode, 0, observed.stderr)
                self.assertEqual(json.loads(observed.stdout)["status"], "OBSERVED")
                self.assertEqual(json.loads(invoke("status", instance="other").stdout)["status"],
                                 "UNREGISTERED")
                self.assertNotEqual(
                    invoke("mode", "--participation", "stopped", instance="other").returncode, 0)
                self.assertEqual((root / "state.json").read_bytes(), before)
                for participation in ("manual", "stopped"):
                    moved = invoke("mode", "--participation", participation)
                    self.assertEqual(moved.returncode, 0, moved.stderr)
                    state = json.loads(moved.stdout)["state"]
                    self.assertEqual((state["mode"], state["active"]["run_id"]), (participation, "one"))
                generation = str(state["active"]["generation"])
                before = (root / "state.json").read_bytes()
                for event, args in (
                    ("begin", ("--run-id", "two", "--generation", generation)),
                    ("mode", ("--participation", "auto")),
                    ("reassess", ()),
                    ("success", ("--run-id", "wrong", "--generation", generation)),
                    ("success", ("--run-id", "one", "--generation", "0")),
                ):
                    self.assertNotEqual(invoke(event, *args).returncode, 0)
                    self.assertEqual((root / "state.json").read_bytes(), before)
                terminal = invoke("success", "--run-id", "one", "--generation", generation,
                                  "--source-comment-id", "101", "--terminal-comment-id", "201")
                self.assertEqual(terminal.returncode, 0, terminal.stderr)
                self.assertEqual(json.loads(terminal.stdout)["status"], "RECORDED")
                state = runner.load(root / "state.json", {})
                self.assertEqual(state[runner._CYCLE_RECEIPTS_KEY], {"101": 201})
                self.assertEqual(json.loads(invoke("status").stdout)["state"]["linear_completed"], 1)
                self.assertIsNone(json.loads(invoke("status").stdout)["state"]["active"])
                self.assertFalse((root / "activity.jsonl").exists())

    def test_missing_registry_does_not_create_uninitialized_cycle_state(self):
        import subprocess
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            result = subprocess.run(
                [sys.executable, str(Path(runner.__file__).resolve()), "cycle",
                 "--state-dir", str(root), "--instance", "claude", "--event", "status"],
                capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((root / "state.lock").exists())
            self.assertFalse((root / "state.json").exists())

    def test_review_preserves_new_requests_and_rejects_stale_generations(self):
        state, _ = self.transition(None, "mode", participation="auto", draw=lambda: 3)
        state, _ = self.transition(state, "reassess")
        state, start = runner.cycle_transition(state, "begin", run_id="review-1", generation=0)
        self.assertEqual(start["kind"], "REASSESS")
        state, _ = self.transition(state, "reassess")
        state, _ = runner.cycle_transition(state, "success", run_id="review-1",
                                           generation=1, draw=lambda: 5)
        self.assertTrue(state["reassess"])
        state, stale = runner.cycle_transition(state, "begin", run_id="review-1", generation=0)
        self.assertEqual(stale["status"], "STALE")
        state, next_review = runner.cycle_transition(state, "begin", run_id="review-2", generation=1)
        self.assertEqual(next_review["kind"], "REASSESS")
        with self.assertRaises(ValueError):
            runner.cycle_transition(state, "success", run_id="review-2", generation=1)

    def test_pause_resume_invalidates_unstarted_request_without_cancelling_active(self):
        state, _ = self.transition(None, "mode", participation="auto", draw=lambda: 3)
        state, _ = runner.cycle_transition(state, "begin", run_id="one", generation=0)
        state, _ = self.transition(state, "mode", participation="manual")
        state, _ = self.transition(state, "mode", participation="auto")
        state, _ = runner.cycle_transition(state, "success", run_id="one", generation=1)
        state, stale = runner.cycle_transition(state, "begin", run_id="delayed", generation=1)
        self.assertEqual(stale["status"], "STALE")
        self.assertEqual(state["linear_completed"], 1)

    def test_expected_kind_rejects_reassessment_race_without_reservation(self):
        state, _ = runner.cycle_transition(None, "mode", participation="auto", draw=lambda: 3)
        before = state["generation"]
        state, _ = runner.cycle_transition(state, "reassess")
        current, result = runner.cycle_transition(
            state, "begin", run_id="stale-linear", generation=before, expected_kind="LINEAR")
        self.assertEqual(result, {"status": "KIND_CHANGED", "next_kind": "REASSESS"})
        self.assertEqual(current, state)
        self.assertIsNone(current["active"])
        self.assertTrue(current["reassess"])
        self.assertEqual(current["generation"], before)
        current, result = runner.cycle_transition(
            state, "begin", run_id="actual-review", generation=before, expected_kind="REASSESS")
        self.assertEqual(result["status"], "RESERVED")
        self.assertEqual(current["active"]["kind"], "REASSESS")
        with self.assertRaises(ValueError):
            runner.cycle_transition(state, "status", expected_kind="LINEAR")

    def test_thresholds_are_selected_after_reassessment(self):
        for limit in range(3, 9):
            with self.subTest(limit=limit):
                state, _ = self.transition(None, "mode", participation="auto", draw=lambda: limit)
                for i in range(limit):
                    state, decision = self.transition(state, "begin", run_id=f"linear-{i}")
                    self.assertEqual(decision["kind"], "LINEAR")
                    state, _ = self.transition(state, "success", run_id=f"linear-{i}")
                state, decision = self.transition(state, "begin", run_id="review")
                self.assertEqual(decision["kind"], "REASSESS")
                state, _ = self.transition(state, "success", run_id="review", draw=lambda: 8)
                self.assertEqual((state["linear_completed"], state["threshold"]), (0, 8))
                state, decision = self.transition(state, "begin", run_id="next")
                self.assertEqual(decision["kind"], "LINEAR")

    def test_duplicate_failure_pause_and_early_reassessment(self):
        state, _ = self.transition(None, "mode", participation="auto", draw=lambda: 4)
        state, _ = self.transition(state, "begin", run_id="one")
        state, decision = self.transition(state, "begin", run_id="one")
        self.assertEqual(decision["status"], "BUSY")
        state, _ = self.transition(state, "mode", participation="manual")
        self.assertIsNotNone(state["active"])
        state, _ = self.transition(state, "success", run_id="one")
        state, decision = self.transition(state, "success", run_id="one")
        self.assertEqual((decision["status"], state["linear_completed"]), ("DUPLICATE", 1))
        state, decision = self.transition(state, "begin", run_id="two")
        self.assertEqual(decision["status"], "PAUSED")
        state, _ = self.transition(state, "mode", participation="auto")
        state, _ = self.transition(state, "begin", run_id="two")
        state, _ = self.transition(state, "failure", run_id="two")
        self.assertEqual(state["linear_completed"], 1)
        state, decision = self.transition(state, "begin", run_id="review")
        self.assertEqual(decision["kind"], "REASSESS")
        state, _ = self.transition(state, "success", run_id="review", draw=lambda: 3)
        state, _ = self.transition(state, "reassess")
        state, decision = self.transition(state, "begin", run_id="early")
        self.assertEqual(decision["kind"], "REASSESS")
        with self.assertRaises(ValueError):
            self.transition(state, "success", run_id="unknown")

    def test_persistence_and_instances_share_existing_state_without_overwriting_jobs(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            runner.save(root/"state.json", {"existing": {"status": "SUCCESS"}})
            self.command(root, "claude", "mode", participation="auto")
            self.command(root, "codex", "mode", participation="stopped")
            start = self.command(root, "claude", "begin", run_id="run-1")
            self.assertEqual(start["kind"], "LINEAR")
            self.command(root, "claude", "mode", participation="stopped")
            done = self.command(root, "claude", "success", run_id="run-1")
            self.assertEqual(done["state"]["linear_completed"], 1)
            self.assertEqual(self.command(root, "codex", "status")["state"]["mode"], "stopped")
            self.assertEqual(runner.load(root/"state.json", {})["existing"], {"status": "SUCCESS"})
            self.assertEqual(self.command(root, "claude", "status")["state"]["threshold"],
                             start["state"]["threshold"])

    def test_invalid_state_and_unknown_terminal_never_advance(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            self.command(root, "claude", "mode", participation="auto")
            self.command(root, "claude", "begin", run_id="one")
            before = (root/"state.json").read_bytes()
            with self.assertRaises(ValueError):
                self.command(root, "claude", "success", run_id="other")
            self.assertEqual((root/"state.json").read_bytes(), before)
            lock = runner.acquire(root/"state.lock")
            try:
                self.assertEqual(self.command(root, "claude", "status")["status"], "BUSY")
            finally:
                lock.close()


if __name__=="__main__":
    unittest.main()
