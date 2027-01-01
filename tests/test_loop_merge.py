from pathlib import Path
import unittest
from unittest import mock

from tools import claude_cycle_adapter as adapter, loop_merge

SHA = "a" * 40
SIGNED = "Signed: Claude Code headless claude-main run-1"


def pr(**over):
    value = {"state": "open", "draft": False, "base": {"ref": "main"}, "body": SIGNED,
             "head": {"sha": SHA, "ref": "claude/x", "repo": {"full_name": "o/r"}}}
    value.update(over)
    return value


class LoopMergeTests(unittest.TestCase):
    def run_merge(self, *, pull=None, ready=True, matched=7, check="success",
                  files=("docs/a.md",), status="modified",
                  mode="100644", thread_author=("Bot", "chatgpt-codex-connector"),
                  ready_again=True):
        calls = []

        def run(argv):
            calls.append(argv)
            if argv[0].endswith("/commits/" + SHA):
                return {"commit": {"message": "x\n\n" + SIGNED}}
            if "check-runs" in argv[0]:
                return {"check_runs": [
                    {"id": i, "name": n, "conclusion": check, "app": {"slug": "github-actions"}}
                    for i, n in enumerate(loop_merge.REQUIRED_CHECKS)]}
            if "/git/trees/" in argv[0]:
                return {"truncated": False, "tree": [{"path": f, "mode": mode} for f in files]}
            if "/files" in argv[0]:
                return [{"filename": f, "status": status} for f in files]
            return {}

        self.resolved = []

        def graphql(query, variables):
            if query == loop_merge._RESOLVE:
                self.resolved.append(variables["thread"])
                return {"data": {"resolveReviewThread": {}}}
            author = dict(zip(("__typename", "login"), thread_author))
            nodes = [{"id": "T1", "isResolved": False,
                      "comments": {"nodes": [{"author": author}]}}]
            return {"data": {"repository": {"pullRequest": {"reviewThreads": {
                "pageInfo": {"hasNextPage": False}, "nodes": nodes}}}}}

        packet = ((pull or pr(), [], [], {7}), None, None)
        result = mock.Mock(ready=ready, matched_review_id=matched)
        later = mock.Mock(ready=ready_again, matched_review_id=matched)
        with mock.patch.object(loop_merge.review_readiness, "_github_review_packet_with_reader",
                               return_value=packet), \
             mock.patch.object(loop_merge.review_readiness, "evaluate",
                               side_effect=[result, later]):
            outcome = loop_merge.merge("o/r", "claude-main", 5, run=run, graphql=graphql)
        merged = [c for c in calls if c[0].endswith("/merge")]
        return outcome, merged

    def test_merges_the_exact_head_when_review_and_checks_pass(self):
        outcome, merged = self.run_merge()
        self.assertEqual(outcome["verdict"], "MERGED")
        self.assertIn("sha=" + SHA, merged[0])
        self.assertEqual(self.resolved, ["T1"])

    def test_refuses_everything_else(self):
        cases = [
            {"ready": False}, {"matched": None}, {"check": "failure"},
            {"files": (".github/workflows/x.yml",)}, {"files": ("tools/a.py",)}, {"files": ("tests/test_a.py",)}, {"status": "renamed"}, {"mode": "120000"},
            {"pull": pr(body=SIGNED.replace("claude-main", "claude-other"))},
            {"thread_author": ("User", "kinoko34077")},
            {"pull": pr(draft=True)}, {"pull": pr(body="unsigned")},
        ]
        for case in cases:
            with self.subTest(case=str(case)):
                outcome, merged = self.run_merge(**case)
                self.assertEqual((outcome["verdict"], merged, self.resolved), ("BLOCK", [], []))

    def test_a_verdict_that_changes_while_listing_threads_resolves_nothing(self):
        outcome, merged = self.run_merge(ready_again=False)
        self.assertEqual((outcome["reasons"], merged, self.resolved),
                         (["CHANGED_WHILE_ADMITTING"], [], []))

    def test_appended_arguments_are_refused(self):
        with mock.patch.object(loop_merge, "merge") as merge:
            self.assertEqual(loop_merge.main(
                ["--repository", "o/r", "--instance", "claude-main", "--pull", "5",
                 "--repository", "other/repo"]), 2)
        merge.assert_not_called()

    def test_shell_syntax_in_the_instance_withholds_the_command(self):
        for instance in ("a;id", "a b", "a$x", "a*"):
            self.assertIsNone(adapter._merge_command("o/r", instance, "/tmp/elsewhere"))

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
