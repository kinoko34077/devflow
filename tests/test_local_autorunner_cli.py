"""Common CLI uses local operator state without creating repository state."""
import datetime as dt
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tools import local_autorunner as runner

SCRIPT = Path(runner.__file__).resolve()
ROOT = SCRIPT.parent.parent


class CommonCliTests(unittest.TestCase):
    def invoke(self, *args, script=SCRIPT, cwd=ROOT):
        return subprocess.run([sys.executable, str(script), *args], cwd=cwd,
                              capture_output=True, text=True, timeout=30)

    def registry(self, root):
        job = {"id": "sample", "enabled": True,
               "schedule": {"type": "daily", "at": (dt.datetime.now().astimezone()+dt.timedelta(hours=12)).strftime("%H:%M")},
               "argv": [sys.executable, "-c",
                        "from pathlib import Path; p=Path('effect'); p.write_text(p.read_text()+'x' if p.exists() else 'x')"],
               "cwd": str(root), "timeout_minutes": 1}
        (root/"jobs.json").write_text(json.dumps({"schema_version": 1, "jobs": [job]}), encoding="utf-8")

    def test_two_real_ticks_share_state_and_do_not_repeat_success(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            self.registry(root)
            for _ in range(2):
                result = self.invoke("tick", "--state-dir", str(root))
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root/"effect").read_text(), "x")
            self.assertEqual(json.loads((root/"state.json").read_text())["sample"]["status"], "SUCCESS")
            self.assertEqual(len((root/"activity.jsonl").read_text().splitlines()), 1)

    def test_three_minute_interval_real_cli(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            self.registry(root)
            cfg = json.loads((root/"jobs.json").read_text())
            cfg["jobs"][0]["schedule"] = {"type": "interval", "minutes": 3}
            (root/"jobs.json").write_text(json.dumps(cfg))
            previous = runner.slot_for(cfg["jobs"][0]["schedule"],
                                      dt.datetime.now().astimezone() - dt.timedelta(minutes=6))
            runner.save(root/"state.json", {"sample": {"slot": previous, "status": "SUCCESS"}})
            for _ in range(2):
                result = self.invoke("tick", "--state-dir", str(root))
                self.assertEqual(result.returncode, 0, result.stderr)
            state = json.loads((root/"state.json").read_text())["sample"]
            self.assertNotEqual(state["slot"], previous)
            self.assertEqual(state["status"], "SUCCESS")
            entries = [json.loads(line) for line in (root/"activity.jsonl").read_text().splitlines()]
            self.assertEqual(len({entry["slot"] for entry in entries}), len(entries))
            self.assertEqual((root/"effect").read_text(), "x" * len(entries))

    def test_once_real_cli_and_existing_periodic_job_share_registry(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            self.registry(root)
            cfg = json.loads((root/"jobs.json").read_text())
            cfg["jobs"].append({**cfg["jobs"][0], "id":"one-request", "schedule":{"type":"once"}})
            (root/"jobs.json").write_text(json.dumps(cfg))
            for _ in range(2):
                r = self.invoke("tick", "--state-dir", str(root))
                self.assertEqual(r.returncode,0,r.stderr)
            self.assertEqual((root/"effect").read_text(),"xx")
            r = self.invoke("run","--job","one-request","--state-dir",str(root))
            self.assertEqual(r.returncode,2,r.stderr)
            self.assertEqual((root/"effect").read_text(),"xx")
            state=json.loads((root/"state.json").read_text())
            self.assertEqual(state["one-request"]["attempts"],1)
            self.assertEqual(state["one-request"]["slot"],"once")

    def test_tracked_entry_requires_explicit_state(self):
        self.assertEqual(self.invoke("tick").returncode, 2)
        self.assertEqual(self.invoke("tick", "--state-dir", ".").returncode, 2)
        self.assertEqual(self.invoke("tick", "--state-dir", str(ROOT)).returncode, 2)

    def test_legacy_standalone_filename_preserves_default(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            script = root/"runner.py"
            shutil.copyfile(SCRIPT, script)
            self.registry(root)
            self.assertEqual(self.invoke("check", script=script).returncode, 0)
            self.assertFalse((root/"state.json").exists())


if __name__ == "__main__":
    unittest.main()
