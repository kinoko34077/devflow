import json
from pathlib import Path
import tempfile
import subprocess
import sys
import unittest

from tools import local_autorunner as runner
from tools.codex_cycle_adapter import native_outcome, record_native_terminal


def events(text, terminal="turn.completed"):
    return ("\n".join(json.dumps(row) for row in [
        {"type":"thread.started","thread_id":"native-1"},
        {"type":"turn.started"},
        {"type":"item.completed","item":{"type":"agent_message","text":text}},
        {"type":terminal,"usage":{"input_tokens":19784,"output_tokens":98}},
    ]) + "\n").encode()


class NativeCodexCycleTests(unittest.TestCase):
    def test_native_terminal_classification(self):
        self.assertEqual(native_outcome(events("work"), 0), "success")
        self.assertEqual(native_outcome(events("CYCLE_HOLD"), 0), "idle")
        self.assertEqual(native_outcome(events("error", "turn.failed"), 1), "failure")
        self.assertIsNone(native_outcome(events("work"), 1))
        self.assertIsNone(native_outcome(events("error", "turn.failed"), 0))
        self.assertIsNone(native_outcome(events("work") + b"broken", 0))
        self.assertIsNone(native_outcome(events("work").splitlines()[0], 0))
        self.assertIsNone(native_outcome(events("work") + events("work"), 0))

    def test_structured_noedit_is_not_progress(self):
        self.assertEqual(native_outcome(events('{"summary":"no justified edit","edits":[]}'),
                                       0, source_replacement=True), "idle")
        self.assertEqual(native_outcome(events('{"summary":"candidate","edits":[{"path":"a.py","before_sha256":"abc","before":"a","after":"b"}]}'),
                                       0, source_replacement=True), "success")
        self.assertIsNone(native_outcome(events("not structured"), 0, source_replacement=True))

    def test_saved_terminal_handoff_and_unknown_retention(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root/"jobs.json").write_text('{"schema_version":1,"jobs":[]}')
            def real_cli(*args):
                return json.loads(subprocess.check_output([sys.executable, "-B", runner.__file__,
                    "cycle", "--state-dir", str(root), "--instance", "codex", *args], text=True))
            real_cli("--event","mode","--participation","auto")
            current=real_cli("--event","status")["state"]
            first=runner.cycle_command(root,"codex","begin",run_id="first",
                                       generation=current["generation"])
            gen=first["state"]["active"]["generation"]
            result=root/"native.jsonl"
            self.assertEqual(record_native_terminal(root,"codex",run_id="first",
                generation=gen,retained_stdout=result,returncode=0)["status"],"UNKNOWN")
            self.assertEqual(runner.cycle_command(root,"codex","status")["state"]["active"]["run_id"],"first")
            result.write_bytes(events('{"summary":"nothing","edits":[]}'))
            terminal=record_native_terminal(root,"codex",run_id="first",generation=gen,
                retained_stdout=result,returncode=0,source_replacement=True)
            self.assertEqual(terminal["status"],"RECORDED")
            self.assertEqual(terminal["state"]["linear_completed"],0)
            self.assertEqual(terminal["state"]["last"]["outcome"],"IDLE")
            self.assertEqual(real_cli("--event","status")["state"],terminal["state"])
            self.assertEqual(record_native_terminal(root,"codex",run_id="first",generation=gen,
                retained_stdout=result,returncode=0,source_replacement=True)["status"],"DUPLICATE")
            # A new independently selected attempt can reserve immediately; no periodic tick.
            second=runner.cycle_command(root,"codex","begin",run_id="second",
                                        generation=terminal["state"]["generation"])
            self.assertEqual(second["status"],"RESERVED")
            runner.cycle_command(root,"codex","mode",participation="manual")
            result.write_bytes(events("work"))
            finished=record_native_terminal(root,"codex",run_id="second",
                generation=second["state"]["active"]["generation"],retained_stdout=result,returncode=0)
            self.assertEqual(finished["state"]["mode"],"manual")
            self.assertEqual(finished["state"]["linear_completed"],1)
            self.assertEqual(runner.cycle_command(root,"codex","begin",run_id="third",
                generation=finished["state"]["generation"])["status"],"PAUSED")
            runner.cycle_command(root,"codex","mode",participation="auto")
            resumed=runner.cycle_command(root,"codex","status")["state"]
            self.assertEqual(runner.cycle_command(root,"codex","begin",run_id="third",
                generation=resumed["generation"])["status"],"RESERVED")


if __name__=="__main__":
    unittest.main()
