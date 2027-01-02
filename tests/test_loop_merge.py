import base64
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tools import claude_cycle_adapter as adapter, loop_merge

SHA = "a" * 40
SIGNED = "Signed: Claude Code headless claude-main run-1"


def pr(**over):
    value = {"state": "open", "draft": False, "base": {"ref": "main", "sha": "b" * 40}, "body": SIGNED,
             "head": {"sha": SHA, "ref": "claude/x", "repo": {"full_name": "o/r"}}}
    value.update(over)
    return value


class LoopMergeTests(unittest.TestCase):
    def run_merge(self, *, pull=None, ready=True, matched=7, check="success",
                  files=("docs/a.md",), status="modified",
                  mode="100644", threads=(), ready_again=True, blob="", comparison_base="b" * 40, mains=("b" * 40,) * 2):
        tips = list(mains)
        calls = []

        def run(argv):
            calls.append(argv)
            if argv[0] == "graphql":
                nodes = [{"id": i, "isResolved": done, "comments": {"nodes": [
                    {"author": {"__typename": kind, "login": login}}]}}
                    for i, done, kind, login in threads]
                # One thread per page.
                at = next((int(a[6:]) for a in argv if a.startswith("after=")), 0)
                page = {"nodes": nodes[at:at + 1], "pageInfo": {
                    "hasNextPage": at + 1 < len(nodes), "endCursor": str(at + 1)}}
                return {"data": {"repository": {"pullRequest": {"reviewThreads": page}}}}
            if argv[0].endswith("/commits/" + SHA):
                return {"commit": {"message": "x\n\n" + SIGNED}}
            if argv[0].endswith("/git/ref/heads/main"):
                return {"object": {"sha": tips.pop(0)}}
            if "check-runs" in argv[0]:
                return {"check_runs": [
                    {"id": i, "name": n, "conclusion": check, "app": {"slug": "github-actions"}}
                    for i, n in enumerate(loop_merge.REQUIRED_CHECKS)]}
            if "/git/trees/" in argv[0]:
                return {"truncated": False, "tree": [{"path": f, "mode": mode, "sha": "d" * 40} for f in files]}
            if "/git/blobs/" in argv[0]:
                return {"content": base64.b64encode(blob.encode()).decode()}
            if "/compare/" in argv[0]:
                self.assertTrue(argv[0].endswith("..." + SHA))
                return {"base_commit": {"sha": comparison_base},
                        "files": [{"filename": f, "status": status} for f in files]}
            if "/files" in argv[0]:
                self.fail("Mutable pull file list must not be used")
            return {}

        packet = ((pull or pr(), [], [], {7}), None, None)
        result = mock.Mock(ready=ready, matched_review_id=matched)
        with mock.patch.object(loop_merge.review_readiness, "_github_review_packet_with_reader",
                               return_value=packet), \
             mock.patch.object(loop_merge.review_readiness, "evaluate", side_effect=[
                 result, mock.Mock(ready=ready_again, matched_review_id=matched)]):
            outcome = loop_merge.merge("o/r", "claude-main", 5, run=run)
        merged = [c for c in calls if c[0].endswith("/merge")]
        self.resolved = [c[-1] for c in calls if c[0] == "graphql" and "mutation" in c[2]]
        return outcome, merged

    def test_merges_the_exact_head_when_review_and_checks_pass(self):
        outcome, merged = self.run_merge()
        self.assertEqual(outcome["verdict"], "MERGED")
        self.assertIn("sha=" + SHA, merged[0])

    def test_refuses_everything_else(self):
        cases = [
            {"ready": False}, {"matched": None}, {"check": "failure"},
            {"comparison_base": "c" * 40}, {"mains": ("",)},
            {"files": (".github/workflows/x.yml",)}, {"files": ("tools/loop_merge.py",)}, {"files": ("tests/test_loop_merge.py",)}, {"status": "renamed"}, {"mode": "120000"},
            {"pull": pr(body=SIGNED.replace("claude-main", "claude-other"))},
            {"pull": pr(draft=True)}, {"pull": pr(body="unsigned")},
        ]
        for case in cases:
            with self.subTest(case=str(case)):
                outcome, merged = self.run_merge(**case)
                self.assertEqual((outcome["verdict"], merged), ("BLOCK", []))

    def test_code_is_admitted_unless_it_judges_publishes_or_runs_in_ci(self):
        protected = loop_merge._protected()
        admitted = lambda name: loop_merge._admitted(name, protected)
        for name in ("docs/a.md", "tools/chat_worker_profile.py", "tests/test_boolean_fact_parser.py"):
            self.assertTrue(admitted(name), name)
        for name in ("tests/test_local_autorunner_cli.py",  # named otherwise, guards a gate
                     "tools/loop_merge.py", "tools/review_readiness.py", "tests/test_loop_merge.py",
                     "tools/pr_scope_effect.py", "tools/reference_seed_provider.py",
                     "tools/kaep_discovery_reader.py", "tools/task_checkpoint_cursor_transport.py", "tools/bootstrap_token_probe.py", "tools/json.py",
                     "tools/__init__.py", "tools/diagnostics/a.py", "tests/helpers.py",
                     ".github/workflows/a.yml", "AGENTS.md", "docs/a.py"):
            self.assertFalse(admitted(name), name)

    def test_a_test_is_judged_by_what_the_head_imports(self):
        files = ("tests/test_boolean_fact_parser.py",)
        outcome, merged = self.run_merge(files=files, status="added", blob="import json\n")
        self.assertEqual(outcome["verdict"], "MERGED")
        for blob in ("from tools import local_autorunner\n", "def broken(:\n",
                     'ARGV = ["python", "-m", "tools.local_autorunner"]\n'):
            outcome, merged = self.run_merge(files=files, status="added", blob=blob)
            self.assertEqual((outcome["reasons"], merged), (["PATHS_NEED_ANOTHER_MERGER"], []))

    def test_the_comparison_follows_main_not_the_pull_requests_old_base(self):
        # pr() still reports the old base; only the ref says where main is now.
        outcome, merged = self.run_merge(mains=("c" * 40,) * 2, comparison_base="c" * 40,
                                         pull=pr(base={"ref": "main", "sha": "a" * 40}))
        self.assertEqual(outcome["verdict"], "MERGED")
        outcome, merged = self.run_merge(mains=("b" * 40, "c" * 40))
        self.assertEqual((outcome["reasons"], merged), (["CHANGED_WHILE_ADMITTING"], []))

    def test_a_verdict_that_changes_while_listing_threads_resolves_nothing(self):
        outcome, merged = self.run_merge(
            threads=(("a", False, "Bot", "chatgpt-codex-connector"),), ready_again=False)
        self.assertEqual((outcome["reasons"], merged, self.resolved),
                         (["CHANGED_WHILE_ADMITTING"], [], []))

    def test_only_open_reviewer_threads_are_resolved_and_only_before_a_merge(self):
        bot = "chatgpt-codex-connector"
        threads = (("a", False, "Bot", bot), ("b", True, "Bot", bot),
                   ("c", False, "User", "someone"), ("d", False, "User", bot),
                   ("e", False, "Bot", bot))
        self.run_merge(threads=threads)
        self.assertEqual(self.resolved, ["id=a", "id=e"])
        self.run_merge(threads=threads, check="failure")
        self.assertEqual(self.resolved, [])

    def test_appended_arguments_are_refused(self):
        with mock.patch.object(loop_merge, "merge") as merge:
            self.assertEqual(loop_merge.main(
                ["--repository", "o/r", "--instance", "claude-main", "--pull", "5",
                 "--repository", "other/repo"]), 2)
        merge.assert_not_called()

    def test_shell_syntax_in_the_instance_withholds_the_command(self):
        for instance in ("a;id", "a b", "a$x", "a*"):
            self.assertIsNone(adapter._merge_command("o/r", instance, "/tmp/elsewhere"))

    def test_body_lines_the_instruction_names_pass_the_review_gate(self):
        instruction = adapter._github_access("o/r", "claude-main", "run-1", "/tmp/elsewhere")[0]
        body = "\n".join(re.findall(r"`(- [^`]+)`", instruction))
        result = loop_merge.review_readiness.evaluate(
            {"body": body, "head": {"sha": "a" * 40}}, [], [], verified_codex_ids=set())
        # Only the review itself is still missing.
        self.assertEqual(result.reason, "No formal review provenance found", body)

    def test_failed_ci_logs_take_exactly_a_repository_and_a_run(self):
        _, argv = adapter._github_access("o/r", "claude-main", "run-1", "/tmp/elsewhere")
        self.assertIn("loop_merge.py --repository o/r --log *)", " ".join(argv))
        self.assertNotIn("gh run", " ".join(argv))
        done = mock.Mock(returncode=0, stdout=b"boom", stderr=b"")
        with mock.patch.object(loop_merge.subprocess, "run", return_value=done) as run, \
                mock.patch("builtins.print"):
            self.assertEqual(loop_merge.main(["--repository", "o/r", "--log", "7"]), 0)
            self.assertEqual(run.call_args[0][0],
                             ["gh", "run", "view", "7", "--repo", "o/r", "--log-failed"])
            run.reset_mock()
            for extra in (["--repository", "o/r", "--log", "7", "--repo", "x/y"],
                          ["--repository", "o/r", "--log", "--repo=x/y"]):
                self.assertEqual(loop_merge.main(extra), 2)
            run.assert_not_called()

    def test_removal_takes_one_tracked_file_outside_claude_settings(self):
        with tempfile.TemporaryDirectory() as repo:
            git = lambda *a: subprocess.run(["git", "-C", repo, *a], check=True, capture_output=True)
            git("init", "-q")
            for name in (".claude/settings.json", "d/a.txt",
                         "tools/loop_merge.py", "tools/review_readiness.py"):
                Path(repo, name).parent.mkdir(exist_ok=True)
                Path(repo, name).write_text("x")
            git("add", "-A")
            git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c")
            previous = os.getcwd()
            os.chdir(repo)
            try:
                with mock.patch("builtins.print"):
                    for path in (".", "d", "*", ".claude/settings.json", ".CLAUDE/settings.json",
                                 "tools/loop_merge.py", "./tools//Review_Readiness.py",
                                 "d/../tools/loop_merge.py"):
                        self.assertEqual(loop_merge.main(
                            ["--repository", "o/r", "--remove", path]), 2, path)
                    self.assertEqual(loop_merge.main(
                        ["--repository", "o/r", "--remove", "d/a.txt"]), 0)
            finally:
                os.chdir(previous)
            self.assertFalse(Path(repo, "d/a.txt").exists())
            self.assertTrue(Path(repo, ".claude/settings.json").exists())
            self.assertTrue(Path(repo, "tools/loop_merge.py").exists())
        _, argv = adapter._github_access("o/r", "claude-main", "run-1", "/tmp/elsewhere")
        self.assertIn("loop_merge.py --repository o/r --remove *)", " ".join(argv))
        self.assertNotIn("git rm", " ".join(argv))

    def test_the_turn_takes_other_work_while_a_pr_waits(self):
        for cwd in (None, "/tmp/elsewhere"):
            instruction = adapter._github_access("o/r", "claude-main", "run-1", cwd)[0]
            self.assertIn("Do not redo what any open PR already covers", instruction)
            self.assertIn("gh api repos/o/r/pulls -X GET -f state=closed", instruction)

    def test_devflow_turns_keep_progress_off_the_shared_parent(self):
        line = "never as a comment on #1416"
        self.assertIn(line, adapter._github_access("kinoko34077/devflow", "claude-main", "run-1")[0])
        self.assertNotIn(line, adapter._github_access("o/r", "claude-main", "run-1")[0])

    def test_command_names_the_runners_interpreter(self):
        command = adapter._merge_command("o/r", "claude-main", "/tmp/elsewhere")
        self.assertTrue(command.startswith(Path(sys.executable).as_posix() + " -B "))
        # An interpreter under a path with spaces falls back to the bare name, as the read command does.
        with mock.patch.object(adapter, "_PYTHON", "python"):
            self.assertTrue(adapter._merge_command(
                "o/r", "claude-main", "/tmp/elsewhere").startswith("python -B "))

    def test_command_is_offered_only_outside_the_turn_checkout(self):
        offered, argv = adapter._github_access("o/r", "claude-main", "run-1", "/tmp/elsewhere")
        self.assertIn("loop_merge.py --repository o/r --instance claude-main --pull <number>", offered)
        self.assertIn("loop_merge.py --repository o/r --instance claude-main --pull *)", " ".join(argv))
        self.assertIn(adapter._source_deny_rule(), argv)
        self.assertTrue(adapter._source_deny_rule().startswith("Edit(//"))
        root = Path(loop_merge.__file__).resolve().parents[1]
        for inside in (root, root / "docs", root.parent):
            self.assertIn("Leave merging to others",
                          adapter._github_access("o/r", "claude-main", "run-1", inside)[0])


if __name__ == "__main__":
    unittest.main()
