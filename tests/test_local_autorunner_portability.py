"""Portable fixed-job runner regression tests."""
import datetime as dt
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from tools import local_autorunner as runner


class PortableRuntimeTests(unittest.TestCase):
    def test_lock_excludes_other_process(self):
        with tempfile.TemporaryDirectory() as td:
            lock = runner.acquire(Path(td)/"runner.lock")
            self.assertIsNotNone(lock)
            code = ("from pathlib import Path; from tools import local_autorunner as runner; "
                    "lock=runner.acquire(Path("+repr(td)+")/'runner.lock'); "
                    "raise SystemExit(0 if lock is None else 1)")
            try:
                p = subprocess.run([sys.executable,"-c",code],cwd=Path(__file__).resolve().parents[1],
                                   capture_output=True,timeout=10)
                self.assertEqual(p.returncode,0,p.stderr)
            finally:
                lock.close()
            next_lock = runner.acquire(Path(td)/"runner.lock")
            self.assertIsNotNone(next_lock)
            next_lock.close()

    @unittest.skipIf(os.name=="nt","POSIX process-group fixture")
    def test_timeout_kills_ordinary_grandchild(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)
            grandchild=("import time; from pathlib import Path; "
                        "Path('ready').write_text('ready'); "
                        "time.sleep(4); Path('survived').write_text('unexpected')")
            child=("import subprocess,sys,time; "
                   "subprocess.Popen([sys.executable,'-c',"+repr(grandchild)+"]); "
                   "time.sleep(30)")
            # Short direct-execute test only; normal registry has integer minutes.
            job={"argv":[sys.executable,"-c",child],"cwd":td,"timeout_minutes":0.04}
            self.assertEqual(runner.execute(job),124)
            self.assertTrue((p/"ready").exists(),"grandchild must have started")
            time.sleep(2.0)
            self.assertFalse((p/"survived").exists())

    def test_periodic_slot_is_not_a_durable_task_identity(self):
        # Document accepted periodic-read semantics, not safe authorization
        # for an effectful or AI-consuming retry.
        t=dt.datetime(2026,12,2,12,0,tzinfo=dt.timezone.utc)
        j={"id":"fixture","enabled":True,"schedule":{"type":"interval","minutes":5}}
        old={"slot":runner.slot_for(j["schedule"],t),"status":"RUNNING",
             "started_at":runner.stamp(t),"attempts":1}
        self.assertFalse(runner.eligible(j,old,t+dt.timedelta(minutes=1)))
        self.assertTrue(runner.eligible(j,old,t+dt.timedelta(minutes=5)))
        old["status"]="FAILED"
        self.assertTrue(runner.eligible(j,old,t+dt.timedelta(minutes=5)))

if __name__=="__main__":
    unittest.main()
