import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tools import claude_cycle_adapter as adapter
from tools import local_autorunner as runner

OK = (0, json.dumps({"type": "result", "subtype": "success", "is_error": False}))
ERROR = (1, json.dumps({"type": "result", "subtype": "success", "is_error": True}))


class ClaudeCycleAdapterTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        runner.cycle_command(self.root, "claude", "mode", participation="auto")
        self.calls = []

    def run_cycle(self, *results, **kwargs):
        queue = list(results)

        def launch(argv, cwd):
            self.calls.append(argv)
            result = queue.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result() if callable(result) else result

        return adapter.run_cycle(self.root, "claude", "/bin/claude", str(self.root),
                                 launch=launch, **kwargs)

    def state(self):
        return runner.cycle_command(self.root, "claude", "status")["state"]

    def test_success_counts_and_passes_only_the_shared_instruction(self):
        self.assertEqual(self.run_cycle(OK, extra=("--resume", "abc")), "SUCCESS")
        self.assertEqual(self.state()["linear_completed"], 1)
        self.assertIsNone(self.state()["active"])
        self.assertEqual(self.calls[0], [
            "/bin/claude", "-p", runner._CYCLE_INSTRUCTIONS["LINEAR"],
            "--output-format", "json", "--resume", "abc"])

    def test_successive_runs_reach_reassessment(self):
        self.assertEqual(self.run_cycle(*[OK] * 9, max_runs=9), "SUCCESS")
        prompts = [call[2] for call in self.calls]
        self.assertIn(runner._CYCLE_INSTRUCTIONS["REASSESS"], prompts)

    def test_error_result_and_launch_failure_are_failures_and_stop(self):
        for result in (ERROR, FileNotFoundError("claude")):
            with self.subTest(result=result):
                self.assertEqual(self.run_cycle(result, OK, max_runs=2), "FAILURE")
                self.assertEqual(self.state()["last"]["outcome"], "FAILURE")
        self.assertEqual(len(self.calls), 2)

    def test_unproven_result_stays_reserved_and_blocks_the_next_run(self):
        self.assertEqual(self.run_cycle((-9, ""), max_runs=2), "UNKNOWN")
        self.assertIsNotNone(self.state()["active"])
        self.assertEqual(self.run_cycle(), "BUSY")
        self.assertEqual(len(self.calls), 1)

    def test_leaving_during_a_run_records_it_and_starts_no_other(self):
        def leave():
            runner.cycle_command(self.root, "claude", "mode", participation="manual")
            return OK

        self.assertEqual(self.run_cycle(leave, max_runs=3), "PAUSED")
        self.assertEqual(self.state()["linear_completed"], 1)
        self.assertEqual(len(self.calls), 1)

    def test_unregistered_instance_is_not_launched(self):
        status = adapter.run_cycle(self.root, "other", "/bin/claude", str(self.root),
                                   launch=lambda *a: self.fail("launched"))
        self.assertEqual(status, "UNREGISTERED")

    def test_classify_never_guesses(self):
        for returncode, stdout in ((0, "text"), (0, "[]"), (0, '{"type":"assistant"}'),
                                   (1, OK[1])):
            self.assertIsNone(adapter.classify(returncode, stdout))


if __name__ == "__main__":
    unittest.main()
