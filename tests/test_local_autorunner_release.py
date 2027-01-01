import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tools import devflow_mcp_release_manager as release
from tools import local_autorunner_release as launcher


SOURCE = Path(__file__).resolve().parents[1]
SHA = "a" * 40


class AutoRunnerReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "releases"
        self.root.mkdir()
        self.fallback = self.base / "fixed" / "tools" / "local_autorunner.py"
        self.fallback.parent.mkdir(parents=True)
        shutil.copyfile(SOURCE / "tools" / "local_autorunner.py", self.fallback)
        self.pin = hashlib.sha256(self.fallback.read_bytes()).hexdigest()
        tree = self.root / "releases" / SHA
        self.candidate = tree / "tools" / "local_autorunner.py"
        self.candidate.parent.mkdir(parents=True)
        shutil.copyfile(self.fallback, self.candidate)
        release.write_marker(self.root, SHA, None, tree_sha256=release.release_tree_digest(tree))
        self.state = self.base / "state"
        self.state.mkdir()
        self.proof = self.state / "proof.txt"
        (self.state / "jobs.json").write_text(json.dumps({"schema_version": 1, "jobs": [{
            "id": "actual-tick", "enabled": True, "schedule": {"type": "once"},
            "cwd": str(self.state), "timeout_minutes": 1,
            "argv": [sys.executable, "-B", "-c",
                     "from pathlib import Path; p=Path('proof.txt'); p.write_text('once');"],
        }]}), encoding="utf-8")

    def _args(self):
        return ["--release-root", str(self.root), "--fallback", str(self.fallback),
                "--fallback-sha256", self.pin, "--state-dir", str(self.state),
                "--runner-python", sys.executable]

    def test_existing_tick_entry_uses_verified_release(self):
        result = subprocess.run([sys.executable, "-I", "-B",
                                 str(SOURCE / "tools" / "local_autorunner_release.py"),
                                 *self._args()], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("VERIFIED_RELEASE " + SHA, result.stdout)
        self.assertEqual(self.proof.read_text(), "once")
        self.assertEqual(json.loads((self.state / "state.json").read_text())["actual-tick"]["attempts"], 1)

    def test_next_tick_adopts_new_verified_source_without_replaying_once(self):
        command = [sys.executable, "-I", "-B",
                   str(SOURCE / "tools" / "local_autorunner_release.py"), *self._args()]
        first = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(first.returncode, 0, first.stderr)
        new_sha = "b" * 40
        new_tree = self.root / "releases" / new_sha
        shutil.copytree(self.candidate.parent.parent, new_tree)
        old_digest = release.release_tree_digest(self.candidate.parent.parent)
        release.write_marker(self.root, new_sha, SHA,
                             tree_sha256=release.release_tree_digest(new_tree),
                             previous_tree_sha256=old_digest)
        second = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("VERIFIED_RELEASE " + new_sha, second.stdout)
        self.assertEqual(len((self.state / "activity.jsonl").read_text().splitlines()), 1)

    def test_selected_runner_failure_never_retries_fixed_runner(self):
        jobs = json.loads((self.state / "jobs.json").read_text())
        jobs["jobs"][0]["argv"][-1] = "from pathlib import Path; Path('proof.txt').write_text('failed'); raise SystemExit(1)"
        (self.state / "jobs.json").write_text(json.dumps(jobs), encoding="utf-8")
        result = subprocess.run([sys.executable, "-I", "-B",
                                 str(SOURCE / "tools" / "local_autorunner_release.py"),
                                 *self._args()], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("VERIFIED_RELEASE " + SHA, result.stdout)
        self.assertNotIn("FIXED_FALLBACK", result.stdout)
        self.assertEqual(len((self.state / "activity.jsonl").read_text().splitlines()), 1)

    def test_tampered_candidate_preserves_explicit_fixed_runner(self):
        self.candidate.write_text("raise AssertionError('do not execute')\n")
        result = subprocess.run([sys.executable, "-I", "-B",
                                 str(SOURCE / "tools" / "local_autorunner_release.py"),
                                 *self._args()], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("FIXED_FALLBACK", result.stdout)
        self.assertEqual(self.proof.read_text(), "once")

    def test_absent_marker_and_pending_rollback_never_select_candidate(self):
        release.record_rollback_epoch(self.root, "LEGACY")
        self.assertEqual(launcher.select_runner(self.root, self.fallback, self.pin),
                         (self.fallback, "FIXED_FALLBACK"))
        release.complete_rollback_epoch(self.root)
        (self.root / "active.json").unlink()
        self.assertEqual(launcher.select_runner(self.root, self.fallback, self.pin),
                         (self.fallback, "FIXED_FALLBACK"))

    def test_selection_changed_during_validation_does_not_start_candidate(self):
        with mock.patch.object(launcher, "selection_revision",
                               side_effect=["old", "new"]):
            self.assertEqual(launcher.select_runner(self.root, self.fallback, self.pin),
                             (self.fallback, "FIXED_FALLBACK"))

    def test_invalid_fixed_pin_refuses_any_runner(self):
        self.fallback.write_text("raise AssertionError('do not execute')\n")
        with self.assertRaises(ValueError):
            launcher.select_runner(self.root, self.fallback, self.pin)

    def test_exec_error_does_not_retry_runner(self):
        with mock.patch.object(launcher.os, "chdir"), mock.patch.object(
            launcher.os, "execv", side_effect=OSError("exec failed")
        ) as execute:
            self.assertEqual(launcher.main(self._args()), 3)
        execute.assert_called_once()
        self.assertIn(str(self.candidate), execute.call_args.args[1])

    def test_no_arbitrary_job_option(self):
        with mock.patch.object(launcher.os, "execv") as execute:
            with self.assertRaises(SystemExit):
                launcher.main(self._args() + ["--job", "other"])
        execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
