from pathlib import Path
import re
import sys
import unittest
from unittest import mock

from tools import claude_cycle_adapter as adapter, loop_merge

SHA = "a" * 40
SIGNED = "Signed: Claude Code headless claude-main run-1"


def pr(**over):
    value = {"state": "open", "draft": False, "base": {"ref": "main", "sha": "b" * 40}, "changed_files": 1, "body": SIGNED,
             "head": {"sha": SHA, "ref": "claude/x", "repo": {"full_name": "o/r"}}}
    value.update(over)
    return value


class LoopMergeTests(unittest.TestCase):
    def run_merge(self, *, pull=None, ready=True, matched=7, check="success",
                  files=("docs/a.md",), status="modified",
                  mode="100644", threads=(), ready_again=True, compare_base="b" * 40, blob="c" * 40, count=None, drift=None):
        calls = []
        pull_reads = 0

        def run(argv):
            nonlocal pull_reads
            calls.append(argv)
            if argv[0] == "repos/o/r/pulls/5":
                pull_reads += 1
                result = pull or pr(changed_files=len(files) if count is None else count)
                if drift and pull_reads == drift[0]:
                    result = {**result, drift[1]: {**result[drift[1]], "sha": "d" * 40}}
                return result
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
            if "check-runs" in argv[0]:
                return {"check_runs": [
                    {"id": i, "name": n, "conclusion": check, "app": {"slug": "github-actions"}}
                    for i, n in enumerate(loop_merge.REQUIRED_CHECKS)]}
            if "/git/trees/" in argv[0]:
                return {"truncated": False, "tree": [
                    {"path": f, "mode": mode, "type": "blob", "sha": blob} for f in files]}
            if "/compare/" in argv[0]:
                self.assertEqual(argv[0], "repos/o/r/compare/" + "b" * 40 + "..." + SHA)
                return {"base_commit": {"sha": compare_base}, "files": [
                    {"filename": f, "status": status, "sha": "c" * 40} for f in files]}
            return {}

        packet = ((pull or pr(changed_files=len(files) if count is None else count), [], [], {7}), None, None)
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
            {"files": (".github/workflows/x.yml",)}, {"files": ("tools/a.py",)}, {"files": ("tests/test_a.py",)}, {"status": "renamed"}, {"mode": "120000"},
            {"pull": pr(body=SIGNED.replace("claude-main", "claude-other"))},
            {"pull": pr(draft=True)}, {"pull": pr(body="unsigned")},
        ]
        for case in cases:
            with self.subTest(case=str(case)):
                outcome, merged = self.run_merge(**case)
                self.assertEqual((outcome["verdict"], merged), ("BLOCK", []))

    def test_comparison_must_match_base_head_and_all_changed_files(self):
        for case in ({"compare_base": "d" * 40}, {"count": 2}, {"blob": "d" * 40},
                     {"files": ("docs/../tools/x.md",)}, {"mode": "120000"}):
            with self.subTest(case=case):
                outcome, merged = self.run_merge(**case)
                self.assertEqual((outcome["verdict"], merged), ("BLOCK", []))

    def test_changed_base_or_head_never_merges(self):
        for field in ("base", "head"):
            for read in (2, 3):
                with self.subTest(field=field, read=read):
                    outcome, merged = self.run_merge(
                        threads=(("a", False, "Bot", "chatgpt-codex-connector"),),
                        drift=(read, field))
                    self.assertEqual((outcome["verdict"], merged), ("BLOCK", []))
                    if read == 2:
                        self.assertEqual(self.resolved, [])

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

    def test_command_names_the_runners_interpreter(self):
        command = adapter._merge_command("o/r", "claude-main", "/tmp/elsewhere")
        self.assertTrue(command.startswith(Path(sys.executable).as_posix() + " -B "))
        with mock.patch.object(adapter.sys, "executable", "/opt/my python/bin/python3"):
            self.assertIsNone(adapter._merge_command("o/r", "claude-main", "/tmp/elsewhere"))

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
